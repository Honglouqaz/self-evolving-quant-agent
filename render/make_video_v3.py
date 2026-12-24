#!/usr/bin/env python3
"""
make_video_v3.py — 口播稿 → TTS 配音 + PPT 背景 + 字幕 → 横版/竖版视频
=====================================================================
在 make_video_v2.py 基础上重写，解决 v2 的三个硬伤：
  v2 硬伤1: 背景按"时间等分 6 段"切 → 幻灯片与内容错位（讲 A 时显示 B）
  v2 硬伤2: 分辨率写死 1280x720 → 无法出竖版（抖音/快手/视频号 9:16）
  v2 硬伤3: 背景标题取"该时段首句前 28 字" → 断句处出现半句话

v3 做法:
  - 幻灯片跟随【章节】：chapter 模式（横版长视频）一章一张
  - 幻灯片跟随句子：chunk 模式（竖版短视频）一句一张大字卡
  - 分辨率任意：--size 1920x1080 / 1080x1920 / 1280x720
  - 幻灯片文案外置：--slides x.json（章节 → [标题, 副标题, 页脚]），缺省自动生成

用法:
  make_video_v3.py <口播稿.md> <输出.mp4> --size 1920x1080 --slides x.json
  make_video_v3.py <竖版稿.md> <输出.mp4> --size 1080x1920 --slide-mode chunk --subs off

口播稿约定:
  【开场】/【第一部分】…/【结尾】      章节标记（决定分镜）
  【画面建议】…                        终止解析（附录，不配音）
  ## 平台微调 等二级标题                 终止解析（附录，不配音）
  > 说明行 / # 标题 / --- / <!--注释-->  一律忽略

依赖: edge-tts, ffmpeg, PIL（均在本机 venv）
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil          # ★[2026-12-08] 提到模块级：IndexTTS 批量合成分支里用了 shutil
                        #   但只在别处函数内 import 过，作用域够不着 ⇒ 报 name 'shutil' is not defined
                        #   ⇒ 整篇回退 edge-tts，白烧 208 秒 IndexTTS 合成时间。
import subprocess
import sys
import time

# ★[2026-11-12] 卡片取词要提「名词主体」，用 jieba 词性标注。
#   注意两个解释器不一致：/opt/data/.venv 有 jieba 0.42.1，/opt/hermes/.venv 没有。
#   所以必须带降级 —— 缺 jieba 时退回正则取锚点，绝不能让生成流程因 ImportError 崩掉。
try:
    import jieba
    import jieba.posseg
    jieba.setLogLevel(60)              # 关掉「Building prefix dict」等噪音
except ImportError:
    jieba = None

import edge_tts
from PIL import Image, ImageDraw, ImageFont, ImageFilter

# ★[2026-12-08] 素材使用清单：渲完必须能证明「103 帧里有几张是真素材」。
#   起因：v4/v5 因 render_gha_backend 丢弃 --assets 而静默降级成纯文字卡，
#   日志只打 stdout、没落盘，人眼抽帧查不出来。MV3_MANIFEST 环境变量启用。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from render_manifest import REC  # noqa: E402
REC.arm()   # 读 MV3_MANIFEST；未设则静默不启用（不能让记录功能影响出片）

# ★[2026-11-04] Windows 控制台默认 GBK，print 任何 emoji 都会 UnicodeEncodeError 崩掉整条渲染
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ★[2026-10-10] 工具迁移：容器工具重组后 /usr/bin/ffmpeg 消失（现于 /usr/local/bin）。
#   同样采用「原路径优先 + 回退」，避免硬编码路径再次拖垮整条发布链。
# ★[2026-12-05] 允许 FFMPEG_BIN 覆盖：Windows 兜底机（家庭/工作电脑）的 ffmpeg 不在 /usr/bin，
#   写死候选表会走到 PATH 兜底、拿到 2018 年的老版本（无 xfade）。
FFMPEG_CANDIDATES = ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"]
if os.environ.get("FFMPEG_BIN"):
    FFMPEG_CANDIDATES = [os.environ["FFMPEG_BIN"]] + FFMPEG_CANDIDATES


# ★2026-12-06 镜头运动导演层（L1 动态化）：运镜按画面语义选，不再全片同一个推近
try:
    from mv3_motion import pick_motion, motion_filter as _motion_filter
except Exception:                                            # noqa: BLE001
    def pick_motion(text, idx=0):
        return "zoom_in"

    def _motion_filter(kind, dur, W, H, fps=25, strength=0.10):
        return (f"scale={int(W * 1.14)}:{int(H * 1.14)},"
                f"zoompan=z='min(zoom+0.00035,1.10)'"
                f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                f":d=1:s={W}x{H}:fps=25,setsar=1")


def _resolve_tool(candidates, name):
    # ★[2026-10-27] 允许环境变量覆盖：容器里走候选路径，Windows 上传 FFMPEG_BIN 指向 ffmpeg.exe
    _env = os.environ.get("FFMPEG_BIN", "").strip()
    if _env and os.path.exists(_env):
        return _env
    for _p in candidates:
        if os.path.exists(_p):
            return _p
    import shutil
    return shutil.which(name) or candidates[0]


FFMPEG = _resolve_tool(FFMPEG_CANDIDATES, "ffmpeg")

# ── 编码器选择（2026-12-06）：CPU 用 libx264；Colab T4 / 魔搭 GPU 通道用 h264_nvenc ──
#   为什么：本渲染器瓶颈在 x264 编码（CPU 软编）。云端免费 GPU 只有 NVENC 能吃到，
#   用 h264_nvenc 能把成片编码时间压到 CPU 的 1/3~1/5。
_NVENC_CACHE = {}


def _has_nvenc():
    if "ok" in _NVENC_CACHE:
        return _NVENC_CACHE["ok"]
    try:
        # ★真编一帧才算可用：`ffmpeg -encoders` 里列出 h264_nvenc 并不代表机器有 NVIDIA 显卡
        #   （NAS 上就是列着但一跑就 "Cannot load libnvcuda"）。
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error",
                            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.1",
                            "-c:v", "h264_nvenc", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120)
        _NVENC_CACHE["ok"] = (r.returncode == 0)
        if not _NVENC_CACHE["ok"]:
            print(f"[编码] nvenc 自检失败（{(r.stderr or '')[-120:].strip()}）⇒ 用 CPU", flush=True)
    except Exception:                                        # noqa: BLE001
        _NVENC_CACHE["ok"] = False
    return _NVENC_CACHE["ok"]


def _gain_plus(db_str, plus_db):
    """把 "-22dB" 这类增益字符串整体加上 plus_db，返回同格式字符串。"""
    try:
        v = float(str(db_str).lower().replace("db", "").strip())
        return f"{v + plus_db:.1f}dB"
    except Exception:                                        # noqa: BLE001
        return str(db_str)


def _mix_chain(voice="0:a", bgm="1:a", total=1.0, bgm_gain="-22dB"):
    """构造「人声 + BGM」混音滤镜链。

    MV3_MIX=classic（默认）：历史做法 —— BGM 固定音量 + amix。
        实测响度只有 -30 LUFS，比平台标准（抖音/B站/YouTube 都是 -14 LUFS）低 16dB，
        手机外放时观众得手动调大音量。

    MV3_MIX=pro：播出级链路（2026-12-06 实测 -14.4 LUFS / -1.5 dBTP）
        1. 人声：85Hz 高通去隆隆声；180Hz −2dB 去浑浊；3.2kHz +2.5dB 提口播清晰度；
           acompressor 压掉句内起伏（-18dB/3:1），让小声字也听得见。
        2. BGM：高通 60Hz / 低通 9kHz（腾出人声频段），淡入 1s、结尾淡出 2s；
           整体 +8dB 作为「无人声时的可听底」，说话时靠侧链压下去。
        3. sidechaincompress：**人声一说话 BGM 自动下潜**（而不是整段压死），
           留出人声频段，句间又能听见音乐 —— 这是与 -22dB 死压的本质区别。
        4. loudnorm：EBU R128 归一到 -14 LUFS / -1.5 dBTP，跨平台音量一致。
    环境变量：MV3_LUFS（默认 -14）、MV3_TRUE_PEAK（-1.5）、MV3_DUCK_RATIO（9）。
    """
    mode = os.environ.get("MV3_MIX", "classic").strip().lower()
    pro = mode in ("pro", "studio", "1", "true", "on")
    fade = (f"afade=t=in:st=0:d=1,"
            f"afade=t=out:st={max(0.0, total - 2.0):.2f}:d=2")
    if not pro:
        return (f"[{bgm}]volume={bgm_gain},{fade}[bg];"
                f"[{voice}][bg]amix=inputs=2:duration=first:dropout_transition=0[a]")
    lufs = os.environ.get("MV3_LUFS", "-14")
    tp = os.environ.get("MV3_TRUE_PEAK", "-1.5")
    ratio = os.environ.get("MV3_DUCK_RATIO", "9")
    bg_vol = _gain_plus(bgm_gain, 8)
    return (
        f"[{voice}]highpass=f=85,"
        f"equalizer=f=180:t=q:w=1:g=-2,equalizer=f=3200:t=q:w=1.4:g=2.5,"
        f"acompressor=threshold=-18dB:ratio=3:attack=8:release=180:makeup=2,"
        f"asplit=2[voice][vs];"
        f"[{bgm}]volume={bg_vol},highpass=f=60,lowpass=f=9000,{fade}[bg];"
        f"[bg][vs]sidechaincompress=threshold=0.05:ratio={ratio}:attack=15:release=420:makeup=1[bgduck];"
        f"[voice][bgduck]amix=inputs=2:duration=first:dropout_transition=0:weights=1 1.35[mix];"
        f"[mix]loudnorm=I={lufs}:TP={tp}:LRA=11[a]"
    )


def _loudness_trim(path, target="-14", tp="-1.5", tries=3):
    """把成片响度逼到目标值（EBU R128）。

    为什么不能只靠滤镜里的 loudnorm：单遍 loudnorm 是动态归一，短片上系统性偏小
    （实测目标 -14 只到 -16.9）；两遍 linear 法能到 -14.0，但**重新解码 AAC 后
    再测又变成 -15.8**（有损编码会吃掉一点响度）。所以这里做**迭代收敛**：
    每轮量当前值 → 差值 >0.5dB 就用纯音量增益补（视频流 copy，只重编音频）+ 限幅护真峰，
    最多 3 轮。出货前必须实测达标，不达标不许落地。
    """
    import json as _json
    import re as _re

    def _probe():
        r = run([FFMPEG, "-hide_banner", "-i", path, "-af",
                 "loudnorm=print_format=json", "-f", "null", "-"], 300)
        txt = (r.stderr or b"").decode("utf-8", "replace")
        m = _re.search(r"\{[^{}]*input_i[^{}]*\}", txt, _re.S)
        if not m:
            return None
        try:
            return _json.loads(m.group(0))
        except Exception:                                    # noqa: BLE001
            return None

    want = float(target)
    try:
        limit = 10 ** (float(tp) / 20.0)      # dBTP → alimiter 的线性阈值
    except Exception:                                        # noqa: BLE001
        limit = 0.841
    cur = None
    for _ in range(tries):
        d = _probe()
        if not d:
            return False
        try:
            cur = float(d["input_i"])
        except Exception:                                    # noqa: BLE001
            return False
        delta = want - cur
        if abs(delta) <= 0.5:
            print(f"   🔊 响度达标 {cur:.1f} LUFS（目标 {want:.0f}）")
            return True
        out2 = str(path) + ".ln.mp4"
        run([FFMPEG, "-y", "-hide_banner", "-i", path, "-c:v", "copy",
             "-af", f"volume={delta:.1f}dB,alimiter=limit={limit:.3f}:level=disabled",
             "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out2], 600)
        if not (os.path.exists(out2) and os.path.getsize(out2) > 50000):
            return False
        os.replace(out2, path)
        print(f"   🔊 响度修正 {cur:.1f} → 目标 {want:.0f}（本轮 {delta:+.1f}dB）")
    return True


def _venc(preset="medium", crf=18):
    """返回 ffmpeg 视频编码参数列表。MV3_ENCODER=nvenc 且硬件支持才用 GPU。"""
    want = os.environ.get("MV3_ENCODER", "x264").lower()
    if want in ("nvenc", "h264_nvenc", "gpu") and _has_nvenc():
        # NVENC 无 crf：用 -cq 近似（+2 抵消 NVENC 在同画质下更激进的量化）
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr",
                "-cq", str(int(crf) + 2), "-b:v", "0"]
    if want in ("nvenc", "h264_nvenc", "gpu") and not _has_nvenc():
        print("[编码] ⚠️ 指定 nvenc 但本机 ffmpeg 无 h264_nvenc ⇒ 回退 libx264", flush=True)
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(int(crf))]


# ★[2026-10-13] edge-tts 出网代理（该库不读环境变量，必须显式传参）。
#   置空（EDGE_TTS_PROXY=）即强制直连；默认走本机 7890。
_TTS_PROXY = os.environ.get("EDGE_TTS_PROXY", "http://127.0.0.1:7890")

# ★[2026-10-08] 阶段计时（默认不输出，MV3_PERF=1 时打印每步耗时）
import time as _time
_T0 = _time.time()
_PERF = os.environ.get("MV3_PERF") == "1"


def perf(msg):
    if _PERF:
        print(f"⏱ [PERF] {msg}: {_time.time() - _T0:.1f}s", flush=True)
# ★[2026-10-10] 字体回退：原路径优先，缺失时回退到项目内 LXGW。
#   背景：容器曾丢失 /usr/share/fonts/truetype/wqy/wqy-zenhei.ttc，脚本只认死路径
#   ⇒ 直接中止成片 ⇒ B站/海外/视频号/抖音/X 整链断。ASS 字幕字体名随所选字体联动，
#   避免 PIL 用了回退字体、字幕却仍请求缺失的 wqy 名而烧成豆腐块。
# ★[2026-11-04] 加 Windows 候选：渲染已派给工作电脑/家庭电脑（NAS 本机 1080p30 仅 2.7fps）。
# 不存在的路径会被 _resolve_font() 自动跳过，Linux 行为不变。
import os as _os
FONT_CANDIDATES = [
    (_os.environ.get("FONT_PATH") or "", "EnvFont"),
    (r"C:\Windows\Fonts\msyh.ttc", "Microsoft YaHei"),
    (r"C:\Windows\Fonts\simhei.ttf", "SimHei"),
    (r"C:\Windows\Fonts\Deng.ttf", "DengXian"),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", "WenQuanYi Zen Hei"),
    ("/opt/data/fonts/LXGWWenKaiLite-Regular.ttf", "LXGW WenKai Lite"),
]


def _resolve_font():
    # ★[2026-10-27] 允许 VIDEO_FONT / VIDEO_FONT_NAME 覆盖（Windows 上字体不在 Linux 路径里）
    _fp = os.environ.get("VIDEO_FONT", "").strip()
    if _fp and os.path.exists(_fp):
        return _fp, os.environ.get("VIDEO_FONT_NAME", "LXGW WenKai Lite").strip()
    for _p, _fam in FONT_CANDIDATES:
        if os.path.exists(_p):
            return _p, _fam
    return FONT_CANDIDATES[0]


FONT, ASS_FONTNAME = _resolve_font()
BG_TOP = (12, 15, 24)
BG_BOTTOM = (32, 26, 62)
ACCENT = (212, 168, 83)      # 金
TXT_MAIN = (226, 229, 238)   # 2026-11-04 原 (240,240,250) 暗底泛光刺眼，改柔和浅灰
TXT_SUB = (158, 170, 198)
GRID = (36, 44, 72)

SECTION_ALIASES = [
    ("开场", ["开场", "片头", "hook", "钩子"]),
    ("第一部分", ["第一部分", "第一", "part1"]),
    ("第二部分", ["第二部分", "第二", "part2"]),
    ("第三部分", ["第三部分", "第三", "part3"]),
    ("第四部分", ["第四部分", "第四", "part4"]),
    ("第五部分", ["第五部分", "第五", "part5"]),
    ("第六部分", ["第六部分", "第六", "part6"]),
    ("第七部分", ["第七部分", "第七", "part7"]),
    ("第八部分", ["第八部分", "第八", "part8"]),
    ("第九部分", ["第九部分", "第九", "part9"]),
    ("第十部分", ["第十部分", "第十", "part10"]),
    ("正片", ["正片", "正文", "主体"]),
    ("结尾", ["结尾", "落地", "总结", "片尾", "结论"]),
]


# ------------------------------------------------ 前 3 秒钩子模板（2026-10-13 立）
# 依据：《全平台作品统计与内容优化总报告》§0 第 3 条、§5.2（抖音）、§5.7（TikTok）、§5.6（YouTube）：
#   抖音「2 秒跳出率」目标 <30%、TikTok「合格播放」≥5 秒、YouTube Intro＝前 30 秒后仍观看比例。
# 做法：开场首帧固定为三种钩子之一（反常识结论 / 具体数字反差 / 疑问句），只放「钩子句」不铺背景；
#      并把钩子类型写进 meta json（<out>.meta.json），供后续按钩子类型归因、做 A/B。
HOOK_KINDS = ("反常识结论", "具体数字反差", "疑问句")
HOOK_BADGE = {"反常识结论": "反常识 · 先说结论",
              "具体数字反差": "数字反差 · 先说数",
              "疑问句": "先问一句"}
_HK_Q = re.compile(r"[？?]|^(为什么|怎么|凭什么|到底|难道|是不是|要不要|有没有)")
_HK_NUM = re.compile(r"\\d|零|一|二|三|四|五|六|七|八|九|十|百|千|万|亿|两|几|半")
_HK_CTR = re.compile(r"倍|%|个百分点|万|亿|降|升|涨|跌|翻|却|反而|比|一半|只剩|多了|少了")
_HK_ODD = re.compile(r"其实|并不是|不是|没人|没想到|反而|竟然|居然|恰恰|误解|错觉|并不|"
                     r"被禁|退场|取消|叫停|反过来|不靠|不用|首次|第一次|结束了|消失了")


def _stamp_hook_badge(png, W, H, badge):
    """给「已生成」的分镜帧叠上钩子标签 —— 用于 --assets 图文分镜路径
    （该路径走 news_slide.render，不经过 render_slide 的 badge 参数）。"""
    from PIL import Image as _I, ImageDraw as _D, ImageFont as _F
    ACC = ACCENT      # ★2026-11-09: 本函数是模块级独立函数，取不到 render_slide 内的 ACC=acc_theme，否则 NameError
    k = W / 1280.0
    tag_size = max(20, int(27 * k))
    img = _I.open(png)
    d = _D.Draw(img)
    ft = _F.truetype(FONT, max(20, int(30 * k)))
    # ★2026-10-15 修复：原位置 (48k, 40k+tag+20k) ≈ (72,127) 与 layout_full 的标题
    #   (96, H*0.115=124) **完全重叠** ⇒ 标签与标题互相糊掉（vision 抽帧核验发现）。
    #   改为**右上角标正下方**：与 tag 右对齐，永不碰标题。
    _m = int(W * 0.05)
    _tw = d.textlength(badge, font=ft)
    bx = int(W - _m - _tw - 15)
    by = int(H * 0.038) + 62
    bb = d.textbbox((bx, by), badge, font=ft)
    d.rectangle([bb[0] - int(10 * k), bb[1] - int(6 * k), bb[2] + int(10 * k), bb[3] + int(6 * k)],
                outline=ACC, width=max(2, int(3 * k)))
    d.text((bx, by), badge, fill=ACCENT, font=ft)
    img.convert("RGB").save(png)
    return True


def opening_hook(sections):
    """取【开场】段第一句作「钩子句」，归类为三种钩子之一。

    返回 (sentence, kind, matched)。matched=False ⇒ 首句没有强钩子信号，
    仍按「反常识结论」模板出图，但 meta 标 needs_rewrite=True，提示改写为三种钩子之一。
    """
    txt = ""
    for sec, lines in sections:
        if sec == "开场" and lines:
            txt = " ".join(lines).strip()
            break
    if not txt:
        for _sec, lines in sections:
            if lines:
                txt = " ".join(lines).strip()
                break
    txt = clean_text(txt)
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?])", txt) if p.strip()]
    sent = (parts[0] if parts else txt)[:60]
    if _HK_Q.search(sent):
        return sent, "疑问句", True
    if _HK_NUM.search(sent) and _HK_CTR.search(sent):
        return sent, "具体数字反差", True
    if _HK_ODD.search(sent):
        return sent, "反常识结论", True
    return sent, "反常识结论", False



# ------------------------------------------------ 封面式钩子卡（2026-12-05 用户定调）
# 依据：用户给的爆款封面样板（屠杀 or 革命 / 真菜吗？/ 被嫌弃的胡适）+
#       docs/content_hook_methodology.md §5「成片：短剧式节奏」。
# 为什么要专门一套渲染：原来前 3 秒只是把钩子句塞进普通文字卡 + 一个小徽标，
#   视觉上和其他卡没差别，观众第一眼看不出"这条和上一条有什么不同" ⇒ 划走。
#   这里改成**封面语言**：冲突大字（两段对峙双色）/ 反问巨字 / 数字巨字三种版式，
#   第 1 帧就是封面，观众点进来看到的和封面一致（不"骗"），完播才不会掉。
HOOK_CARD_KINDS = ("clash", "ask", "num")


def hook_cards_from_md(md_path):
    """从稿件顶部读 <!--HOOKCARD kind:A|B|C--> 注释行。
    ★[2026-12-05] 为什么不用命令行参数：整条链路要过 Windows worker（cmd.exe），
      单引号在 cmd 里不是引号，带空格与中文的 --hook-card 会被切成多个参数
      （实测 error: unrecognized arguments: 9000 倍' …）。写进稿子用 UTF-8 传输，
      任何后端都不需要转义。"""
    out = []
    try:
        for raw in open(md_path, encoding="utf-8"):
            m = re.match(r"\s*<!--\s*HOOKCARD\s+(.+?)--\s*>", raw)
            if m:
                out.append(m.group(1).strip())
    except Exception:                                        # noqa: BLE001
        return []
    return out


def _hc_wrap(d, text, font, maxw, max_lines=4):
    """按词断行（jieba 分词；无 jieba 退回按字）。
    ★[2026-12-05 vision 抽帧发现] 纯按字断行会把「游戏」拆成「从游 / 戏涨到…」，
      中文排版里断词比断行难看得多。有 jieba 就按词走，超宽单词再退回按字。"""
    toks = None
    try:
        import jieba
        toks = list(jieba.cut(text))
    except Exception:                                        # noqa: BLE001
        toks = None
    if not toks:
        toks = list(text)
    lines, cur = [], ""
    for tk in toks:
        if d.textlength(cur + tk, font=font) <= maxw:
            cur += tk
            continue
        if cur:
            lines.append(cur)
            cur = ""
            if len(lines) >= max_lines:
                return lines, False
        if d.textlength(tk, font=font) <= maxw:
            cur = tk
        else:                                                # 单词自身超宽 → 按字硬切
            for ch in tk:
                if d.textlength(cur + ch, font=font) <= maxw:
                    cur += ch
                else:
                    lines.append(cur)
                    cur = ch
                    if len(lines) >= max_lines:
                        return lines, False
    if cur:
        lines.append(cur)
    return lines, len(lines) <= max_lines


def _hc_fit(d, text, maxw, start, min_size, max_lines, font_path):
    """二分字号，使 text 在 maxw 内不超过 max_lines 行"""
    lo, hi, best = min_size, start, None
    while lo <= hi:
        mid = (lo + hi) // 2
        f = ImageFont.truetype(font_path, mid)
        lines, ok = _hc_wrap(d, text, f, maxw, max_lines)
        if ok:
            best = (mid, f, lines)
            lo = mid + 1
        else:
            hi = mid - 1
    if best is None:
        f = ImageFont.truetype(font_path, min_size)
        lines, _ = _hc_wrap(d, text, f, maxw, max_lines)
        best = (min_size, f, lines)
    return best


def render_hook_card(out_png, W, H, kind, parts, brand="", tag="", idx=0):
    """封面式钩子卡。kind: clash(两段对峙) / ask(反问巨字) / num(数字巨字)"""
    RED, WHITE, GOLD = (255, 92, 95), (242, 246, 252), (232, 193, 112)
    CYAN, GRAY = (0, 229, 255), (150, 165, 185)
    top, bot = (10, 16, 30), (18, 34, 56)
    img = Image.new("RGB", (W, H), top)
    d = ImageDraw.Draw(img)
    for yy in range(H):                       # 竖向渐变
        t = yy / max(1, H - 1)
        d.line([(0, yy), (W, yy)], fill=tuple(int(top[c] + (bot[c] - top[c]) * t) for c in range(3)))
    step = max(24, W // 40)                   # 网格
    for xx in range(0, W, step):
        d.line([(xx, 0), (xx, H)], fill=(22, 40, 62))
    for yy in range(0, H, step):
        d.line([(0, yy), (W, yy)], fill=(22, 40, 62))
    d.rectangle([0, 0, max(6, W // 150), H], fill=CYAN)      # 左侧品牌色条

    k = W / 1280.0
    safe = int(H * 0.05) if H > W else 0
    f_tag = ImageFont.truetype(FONT, max(22, int(26 * k)))
    if tag:
        d.text((int(56 * k), safe + int(34 * k)), tag, fill=CYAN, font=f_tag)
    if brand:                                  # 右下署名
        f_b = ImageFont.truetype(FONT, max(18, int(22 * k)))
        d.text((W - int(48 * k), H - int(52 * k)), brand, fill=GRAY, font=f_b, anchor="rs")
    _badge = {"clash": "冲突 · 先看对比", "ask": "悬念 · 答案在片尾", "num": "数字 · 先给结论"}.get(kind, "")
    if _badge:
        f_bd = ImageFont.truetype(FONT, max(20, int(24 * k)))
        bw = d.textlength(_badge, font=f_bd)
        d.rectangle([W - bw - int(30 * k) - int(56 * k), safe + int(28 * k),
                     W - int(56 * k), safe + int(28 * k) + int(46 * k)], outline=GOLD, width=max(2, int(2 * k)))
        d.text((W - bw - int(20 * k) - int(56 * k), safe + int(36 * k)), _badge, fill=GOLD, font=f_bd)

    maxw = int(W * 0.86)
    if kind == "clash" and len(parts) >= 2:
        a, b = parts[0], parts[1]
        start = int(H * 0.17) if H > W else int(H * 0.20)
        sa, fa, la = _hc_fit(d, a, int(maxw * 0.44), start, int(start * 0.35), 2, FONT)
        sb, fb, lb = _hc_fit(d, b, int(maxw * 0.44), start, int(start * 0.35), 2, FONT)
        fs = min(sa, sb)
        fa = ImageFont.truetype(FONT, fs)
        fb = ImageFont.truetype(FONT, fs)
        wa = max(d.textlength(x, font=fa) for x in la)
        wb = max(d.textlength(x, font=fb) for x in lb)
        slash = "/"
        f_s = ImageFont.truetype(FONT, int(fs * 0.72))
        ws = d.textlength(slash, font=f_s)
        total = wa + ws + wb + int(40 * k)
        sc = min(1.0, (W * 0.90) / max(1.0, total))
        if sc < 1.0:                            # 整体超宽 → 等比缩
            fs = max(24, int(fs * sc))
            fa = ImageFont.truetype(FONT, fs)
            fb = ImageFont.truetype(FONT, fs)
            f_s = ImageFont.truetype(FONT, int(fs * 0.72))
            wa = max(d.textlength(x, font=fa) for x in la)
            wb = max(d.textlength(x, font=fb) for x in lb)
            ws = d.textlength(slash, font=f_s)
            total = wa + ws + wb + int(30 * k)
        x = (W - total) // 2
        y = H // 2 - int(fs * 0.75)
        for ln in la:
            d.text((x + (wa - d.textlength(ln, font=fa)) / 2, y), ln, font=fa, fill=RED)
            y += int(fs * 1.12)
        yb = H // 2 - int(fs * 0.75)
        xb = x + wa + ws + int(20 * k)
        for ln in lb:
            d.text((xb + (wb - d.textlength(ln, font=fb)) / 2, yb), ln, font=fb, fill=WHITE)
            yb += int(fs * 1.12)
        d.text((x + wa + int(6 * k), H // 2 - int(fs * 0.42)), slash, font=f_s, fill=GOLD)
        if len(parts) >= 3:                     # 第三段作说明行
            # ★[2026-12-05 vision 抽帧发现] 原来 ny = H/2 + fs*0.85，两行大字时正好压在
            #   第二行数字上（"1128倍"被"288GB"压住）。改为**独立区间**：
            #   大字块底部 + 40px 之后再画，且离底部筹码留 120px 余量。
            f_n = ImageFont.truetype(FONT, max(22, int(28 * k)))
            nl, _ = _hc_wrap(d, parts[2], f_n, maxw, 2)
            _block_bottom = H // 2 - int(fs * 0.75) + len(la) * int(fs * 1.12)
            ny = max(_block_bottom + int(40 * k), H // 2 + int(fs * 0.55))
            ny = min(ny, H - int(140 * k))
            for ln in nl:
                d.text((W // 2, ny), ln, font=f_n, fill=GRAY, anchor="ma")
                ny += int(f_n.size * 1.35)
    elif kind == "num":
        head = parts[0] if parts else ""
        tail = parts[1] if len(parts) > 1 else ""
        fs = int(H * 0.30) if H > W else int(H * 0.22)
        fn, lines, fs = None, [head], fs
        while fs > 28:
            fn = ImageFont.truetype(FONT, fs)
            if d.textlength(head, font=fn) <= maxw:
                break
            fs = int(fs * 0.86)
        fn = ImageFont.truetype(FONT, fs)
        d.text((W // 2, H // 2 - int(fs * 0.28)), head, font=fn, fill=GOLD, anchor="mm")
        if tail:
            f_t, tl = None, []
            size, f_t, tl = _hc_fit(d, tail, maxw, max(24, int(40 * k)), 22, 2, FONT)
            ty = H // 2 - int(fs * 0.28) + int(fs * 0.62)
            for ln in tl:
                d.text((W // 2, ty), ln, font=f_t, fill=WHITE, anchor="ma")
                ty += int(f_t.size * 1.3)
    else:                                       # ask（默认）
        text = parts[0] if parts else ""
        start = int(H * 0.085) if H > W else int(H * 0.13)
        size, f_q, ql = _hc_fit(d, text, maxw, start, int(start * 0.42), 4, FONT)
        line_h = int(size * 1.34)
        y0 = H // 2 - (len(ql) * line_h) // 2
        for i, ln in enumerate(ql):
            d.text((W // 2, y0 + i * line_h), ln, font=f_q, fill=WHITE, anchor="ma")
        if len(parts) > 1:
            f_s2 = ImageFont.truetype(FONT, max(22, int(28 * k)))
            d.text((W // 2, y0 + len(ql) * line_h + int(28 * k)), parts[1],
                   font=f_s2, fill=CYAN, anchor="ma")
    img.convert("RGB").save(out_png)
    return True


# ---------------------------------------------------------------- 解析

def normalize_section(name):
    # ★[2026-12-24 修根因] 原来用 `if k in name`（子串匹配）→ 章节标题里出现「第一」
    #   就会被绑成「第一部分」：实测 2026-12-24 稿【第二部分 · 第一名一年只卖 4800 万】
    #   被判成「第一部分」，整条内容并进上一条、该章还丢了截图。
    #   改为「只在开头匹配 + 取最长别名」：既认「第N部分/partN」，也不误伤标题正文。
    nm = re.sub(r"\\s+", "", name)
    best = None
    for canon, keys in SECTION_ALIASES:
        for k in keys:
            if nm == k or nm.startswith(k):
                if best is None or len(k) > len(best[0]):
                    best = (k, canon)
    return best[1] if best else None


def parse_script(md_path):
    """口播稿 → [(章节, [文案行])]；【画面建议】/二级标题之后视为附录，不再解析。"""
    sections, current, lines = [], "开场", []
    stop = False
    with open(md_path, encoding="utf-8") as f:
        for raw in f:
            s = raw.strip()
            if stop or not s:
                continue
            if s.startswith("<!--"):
                continue
            # ★[2026-10-07 用户要求] 跳过「制作信息」行 —— 时长/字数/字幕/镜头/分屏/画面 这类
            #   元信息若被当正文会直接念出来（实测会听到"口播时长约4分钟"）。此处做兜底过滤，
            #   因为提示词只能"要求"模型别写，不能保证它听话。
            if re.search(r"(时长|字数|字幕规则|镜头|分屏|画面建议|旁白字数|口播时长)", s) \
               and not s.startswith(("【", "#")):
                continue
            if re.match(r"^\*\*[^*]{2,12}\*\*\s*[：:]", s) \
               and re.search(r"(时长|字数|字幕|镜头|画面|分屏|秒)", s):
                continue
            if "【" in s and "】" in s:
                name = s.lstrip("#").strip().strip("【】").strip()
                if "画面建议" in name:
                    if lines:
                        sections.append((current, lines))
                    lines, stop = [], True
                    continue
                if name.startswith("画面"):
                    continue
                canon = normalize_section(name)
                if canon:
                    if lines:
                        sections.append((current, lines))
                    current, lines = canon, []
                    continue
                # ★2026-11-04 修复：不在白名单里的章节名不再丢弃。
                #   口播稿的章节名是内容化的（「一条线：Token 在涨，账单也在涨」），
                #   原来一律 None → 全塞进开场 → 42 句 1 张图 105 秒不动。
                _nm = re.sub(r"\s+", "", name)
                _mm = re.search(r"[（(](\d+)/(\d+)[）)]$", _nm)
                _suffix = f" {_mm.group(1)}/{_mm.group(2)}" if _mm else ""
                _core = re.sub(r"[（(]\d+/\d+[）)]$", "", _nm)
                _budget = 16 - len(_suffix)
                _core = _core[:_budget] if len(_core) <= _budget else _core[:_budget - 1] + "…"
                use = (_core + _suffix) or None
                if use:
                    if lines:
                        sections.append((current, lines))
                    current, lines = use, []
                continue
            if re.match(r"\s*<!--\s*HOOKCARD", s):   # 钩子卡声明，不参与正文解析
                continue
            if re.match(r"^#{2,}\s", s):      # 二级标题 = 附录开始
                if lines:
                    sections.append((current, lines))
                lines, stop = [], True
                continue
            if s.startswith("#") or s.startswith(">") or s.startswith("---") or s.startswith("|"):
                continue
            if s.startswith("- ") and any(k in s for k in ("画面", "字幕", "分镜")):
                continue
            lines.append(s)
    if lines and not stop:
        sections.append((current, lines))
    return sections


def load_slides(path):
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out = {}
    for k, v in data.items():
        if isinstance(v, list) and len(v) >= 1:
            title = v[0]
            sub = v[1] if len(v) > 1 else ""
            foot = v[2] if len(v) > 2 else ""
        else:
            title, sub, foot = str(v), "", ""
        out[normalize_section(k) or k] = (title, sub, foot)
    return out


def split_sentences(text, max_chars):
    parts = re.split(r"(?<=[。！？!?；;])", text)
    chunks, cur = [], ""
    for p in parts:
        if len(cur) + len(p) > max_chars and cur:
            chunks.append(cur)
            cur = p
        else:
            cur += p
    if cur.strip():
        chunks.append(cur)
    return [c.strip() for c in chunks if c.strip()]


def build_chunks(lines, max_chars):
    """一段文字 → TTS 分块；短视频稿一行一句，长稿按句切"""
    chunks = []
    for ln in lines:
        ln = ln.strip()
        if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", ln):   # 纯符号/装饰行（"**"、"---"）跳过
            continue
        if ln.startswith(("- ", "* ")):
            ln = ln[2:].strip()
        if not ln:
            continue
        # ★[2026-11-12 用户「每个资讯最后的网址是不用读的」]
        #   资讯稿的行格式是：标题 | 正文 | 来源 | 日期 | URL
        #   原来整行塞给 TTS ⇒ 会念「斜杠斜杠 w w w 点 163 点 com ...」，
        #   且被念成独立的 5 个语音块（v3 实测 18 块里 5 块是网址）。
        #   改：按 | 切开后逐段处理（**不要 join 回整行**，否则一条资讯变 114 字的长块，
        #   卡片装不下也没法一句话一张卡），来源/日期/网址一律丢。
        parts = [p.strip() for p in ln.split("|") if p.strip()]
        parts = [p for p in parts
                 if not re.match(r"^https?://", p)          # URL
                 and not re.match(r"^//", p)                # 协议相对 URL
                 and not re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$", p)]   # 纯日期
        if len(parts) >= 3:
            parts = parts[:2]                                # 丢来源（第3段起）
        for p in parts:
            p = p.strip(" ，,。")
            if not p:
                continue
            if len(p) <= max_chars:
                chunks.append(p)
            else:
                # split_sentences 只按句号/问号切，长句没标点时仍会整块吐出来
                # （实测 90 字一块，一块塞两三条信息，卡片只能覆盖其中一条 ⇒ 对不上）
                # 所以超过 2×max_chars 的块再按逗号顿号做二级切分。
                # ★但必须累积到够长才出块：直接切会得到「维护股票」「债券」这种 2~4 字碎片，
                #   变成两张独立卡片，比长块更糟（实测 v4 出现过）。
                MIN_CHUNK = 8
                for s in split_sentences(p, max_chars):
                    if len(s) <= max_chars * 2:
                        chunks.append(s)
                        continue
                    buf = ""
                    for seg in re.split(r"[，,、；;]", s):
                        seg = seg.strip(" ，,。")
                        if not seg:
                            continue
                        buf = f"{buf}，{seg}" if buf else seg
                        if len(buf) >= MIN_CHUNK:
                            chunks.append(buf)
                            buf = ""
                    if buf:                                   # 尾巴不够长就并进上一块
                        if chunks and len(buf) < MIN_CHUNK:
                            chunks[-1] = f"{chunks[-1]}，{buf}"
                        else:
                            chunks.append(buf)
        continue
    return chunks


# ---------------------------------------------------------------- 卡片取词
# ★[2026-11-12 用户反馈「卡片大字和底部字幕是同一句话，别扭」]
#   原来 chunk 模式的卡片大标题直接取 TTS 那句话 ⇒ 和底部字幕一字不差，看着像重复了一遍。
#   改成卡片只留「视觉锚点」：数字+单位 > 英文/品牌名 > 引号内容 > 退化为短截前段。
#   字幕继续放完整句，两者分工：卡片一眼抓住重点，字幕跟着语音读。
_CARD_UNIT = (r"(?:个小时|个分钟|个工作日|"
              r"%|％|倍|万亿|亿美元|亿美金|万元|亿元|万家|万个|万人|"
              r"万|亿|千|百|年|月|日|天|小时|分钟|秒|美元|美金|元|块|条|个|家|人|次|点|bp)")

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}
_CN_MULT = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}

def _cn2num(s):
    """中文数字 → 整数（一到两亿，够覆盖口语稿）。'一千'→1000 '三十'→30"""
    total, section, num = 0, 0, 0
    for ch in s:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch]
        elif ch in _CN_MULT:
            m = _CN_MULT[ch]
            if m >= 10000:
                section = (section + num) * m
                total += section
                section = 0
            else:
                section += (num or 1) * m
            num = 0
        else:
            return None
    return total + section + num


def card_key_batch(texts, limit=16, timeout=90):
    """一次 LLM 调用，把每句压成 <=limit 字的卡片短语。返回 dict{原文: 卡片}

    ★[2026-11-12 为什么必须用 LLM]
      用户两个反馈是矛盾的两端：
        ①「卡片和字幕是同一句话，别扭」 ⇒ 不能照搬整句
        ②「卡片中的文字不全」          ⇒ 也不能只留数字碎片（「4200亿元」丢了「回购增持贷款」）
      中间的「核心短语」需要语义判断，正则/jieba 做不出来 —— 实测 4 版：
        碎片版 → 「4200亿元」「1000个」（丢主语）
        整句版 → 「央行发布三季度货币政策执行报告」（又重复了）
      所以交给 LLM，一次请求处理全部句子（18 句一次，成本可忽略）。
      失败/超时一律返回 {}，调用方自动退回 card_key() 规则版，绝不让生成流程挂掉。
    """
    if not texts:
        return {}
    try:
        import urllib.request as _ur
        env = {}
        for ln in open("/opt/data/.env", encoding="utf-8", errors="ignore"):
            if "=" in ln and not ln.strip().startswith("#"):
                k, v = ln.split("=", 1)
                env[k.strip().replace("export ", "")] = v.strip()
        key = env.get("OPENCODE_GO_API_KEY_2") or env.get("OPENCODE_GO_API_KEY") or ""
        if not key:
            return {}
        numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(texts))
        prompt = (
            f"下面是{len(texts)}条中文资讯口播，按顺序排列（相邻几条常常属于同一条资讯）。\n"
            f"为每一条生成一个**卡片标签**，用于视频画面中央的大字。\n"
            f"硬性要求：\n"
            f"- 必须是【主题标签】，不是原句的压缩、也不是原句的连续片段\n"
            f"- 不超过{limit}个汉字，通常 4~8 字就够\n"
            f"- 标签里能带数字就带（数字比形容词有信息量），格式如「估值1.4万亿」「CPI 0.3%」\n"
            f"- 相邻几条属于同一主题时，标签要互相区分（有的给主体、有的给数字、有的给结论），\n"
            f"  绝不允许两条输出一模一样的内容\n"
            f"- 不要标点、不要序号、不要解释\n"
            f"示例：\n"
            f"  原句：谷歌Gemini 4 Carbon全球全量开放\n"
            f"  标签：Gemini 4 Carbon\n"
            f"  原句：面向付费开发者，企业与AI Ultra用户开放\n"
            f"  标签：开放范围\n"
            f"  原句：继续实施适度宽松货币政策\n"
            f"  标签：货币政策\n"
            f"  原句：9月末股票回购增持贷款签约超4200亿元\n"
            f"  标签：回购增持4200亿\n"
            f"  原句：核心CPI环比0.3%连续三个月持平\n"
            f"  标签：CPI 0.3%\n"
            f"现在处理这{len(texts)}条，严格按「行号. 标签」逐行输出，不要多余内容：\n{numbered}"
        )
        payload = {"model": "deepseek-v4.1-flash",
                   "messages": [{"role": "user", "content": prompt}],
                   "max_tokens": 800, "temperature": 0.2, "reasoning_effort": "none"}
        req = _ur.Request("https://opencode.ai/zen/go/v1/chat/completions",
                          data=json.dumps(payload).encode(),
                          headers={"Authorization": f"Bearer {key}",
                                   "Content-Type": "application/json",
                                   "User-Agent": "curl/8.5.0",
                                   "x-opencode-session": f"card-{int(time.time())}"})
        with _ur.urlopen(req, timeout=timeout) as resp:
            body = json.load(resp)
        out = body["choices"][0]["message"]["content"].strip()
        res = {}
        for ln in out.splitlines():
            m = re.match(r"^\s*(\d+)\s*[.、:：]\s*(.+?)\s*$", ln)
            if not m:
                continue
            idx = int(m.group(1)) - 1
            val = re.sub(r"[「」\"'《》]", "", m.group(2)).strip()
            if 0 <= idx < len(texts) and val:
                res[texts[idx]] = val[:limit]
        return res
    except Exception:
        return {}


def card_key(text, limit=16):
    """从一句话里提炼卡片大标题：保留「名词主体 + 关键数字」，不复述整句。

    ★[2026-11-12 用户反馈「卡片中的文字不全」]
      上一版只抓数字+单位（「9月 超4200亿元」），把「股票回购增持贷款」这个主语丢了，
      「1000个 30个小时」也丢了「智能体」——锚点有了但意思不完整。
      改：jieba 词性标注，按原文顺序提「名词/专名/英文」+「数字短语」，重组成短句。
    返回空串 = 这句没有可提炼的主体 ⇒ 调用方用章节+序号，绝不截句子前 N 字。
    """
    t = re.sub(r"\s+", " ", str(text)).strip()
    if not t:
        return ""
    t = re.sub(r"//\S+", " ", t)
    t = re.sub(r"[（(][^）)]{0,30}[）)]", " ", t)
    t = t.strip(" ，,。.、：:|｜")

    # 中文数字 → 阿拉伯（「一千个智能体」「三十个小时」必须能提出来）
    def _sub_cn(m):
        v = _cn2num(m.group(1))
        return f"{v}{m.group(2)}" if v else m.group(0)
    t = re.sub(r"([零一二两三四五六七八九十百千万亿]+)"
               r"(小时|分钟|个月|美元|美金|万亿|亿元|万元|个|条|家|倍|年|天|月|号|人|元|块|次|点|%)",
               _sub_cn, t)

    # ★[2026-11-12 第 4 版] 前几版都用「分词重组」，实测全不可靠：
    #   jieba.cut 与 posseg.cut 分词结果不一致，数字又常和单位黏成一词，
    #   结果输出「4200亿元」（丢了主语）/「1000个」（丢了智能体）/空。
    #   改为**在原文上做子句选择 + 轻量修剪**：不重组、不丢字，只在超长时删修饰语。
    NUM_UNIT = re.compile(rf"[约近超逾破]?\s*\d[\d,.]*\s*{_CARD_UNIT}")

    # 1) 切子句（顿号也切，长句常靠顿号分段）
    clauses = [c.strip(" 。.、，,") for c in re.split(r"[，,；;、。！？!?]", t)]
    clauses = [c for c in clauses if c and re.search(r"[\u4e00-\u9fffA-Za-z]", c)]
    if not clauses:
        return ""

    # 2) 打分：含数字最重要；长度落在 [8, limit] 最理想
    def _score(c):
        s = 0.0
        s += 3.0 if NUM_UNIT.search(c) else 0.0
        s += 1.5 if 8 <= len(c) <= limit else 0.0
        s += 0.5 if 4 <= len(c) < 8 else 0.0
        s -= max(0, len(c) - limit) * 0.4        # 超长要修剪，扣分
        return s

    frag = max(clauses, key=_score)

    # 3) 超长就修剪：先删开头的纯时间/来源修饰，再收到第一个数字单位为止
    if len(frag) > limit:
        frag2 = re.sub(r"^\d{1,2}\s*月[末初]?[份]?|^据[^，,]{0,6}|^介绍价|^计划|^目标", "", frag).strip()
        if frag2:
            frag = frag2
    if len(frag) > limit:
        m = NUM_UNIT.search(frag)
        if m and m.end() >= 6:
            frag = frag[:m.end()]
    if len(frag) > limit:
        frag = frag[:limit]

    return frag.strip(" ，,、。")






# ---------------------------------------------------------------- 幻灯片

_SPLIT_AFTER = "。！？；：、，,;?!"


def wrap_by_width(text, font, max_w, max_lines=3):
    """按语义单元（标点）打包成行。
    为什么不用"逐字符断行"：那会把「15 个数据库」拆成「15 个数据 / 库」，
    短视频大字卡出现孤字/断词会显得非常粗糙。
    """
    text = text.replace("\n", " ")
    units, cur = [], ""
    for ch in text:
        cur += ch
        if ch in _SPLIT_AFTER:
            units.append(cur)
            cur = ""
    if cur.strip():
        units.append(cur)

    def w(s):
        b = font.getbbox(s)
        return b[2] - b[0]

    lines, cur = [], ""
    for u in units:
        if not cur:
            cur = u
        elif w(cur + u) <= max_w:
            cur += u
        else:
            lines.append(cur.rstrip())
            cur = u
    if cur.strip():
        lines.append(cur.rstrip())

    # 单个语义单元本身就超宽 → 回退到逐字符断行
    fixed = []
    for ln in lines:
        if w(ln) <= max_w:
            fixed.append(ln)
            continue
        c = ""
        for ch in ln:
            if w(c + ch) > max_w and c:
                fixed.append(c)
                c = ch
            else:
                c += ch
        if c:
            fixed.append(c)
    lines = fixed

    # 末行只剩 1-2 个可见字符 → 把上一行最后一个语义单元挪下来一起显示（避免孤字）
    if len(lines) >= 2 and len(lines[-1].strip("，。、；：！？")) <= 2 and len(lines) > max_lines:
        merged = lines[-2].rstrip() + lines[-1]
        if w(merged) <= max_w:
            lines = lines[:-2] + [merged]
    if len(lines) > max_lines:
        return None
    return lines


def fit_text(text, max_w, max_h, base_size, min_size):
    size = base_size
    while size >= min_size:
        font = ImageFont.truetype(FONT, size)
        lines = wrap_by_width(text, font, max_w, max_lines=5)
        # ★孤字修复（2026-11-04）：末行 ≤2 字时把上一行末尾的字挪下来，避免「以来最/高」这种断行
        # ★断词修复（2026-11-04）：vision 抓出「2003年以 / 来最高」——把固定词拆开了
        _GLUE = ("以来", "之前", "之后", "以上", "以下", "之间", "左右", "上下", "同比", "环比")
        if lines and len(lines) >= 2:
            _fixed = True
            while _fixed:
                _fixed = False
                tail, nxt = lines[-2], lines[-1]
                for g in _GLUE:
                    # 上一行以词的前半结尾 & 下一行以词的后半开头 → 把整个词搬到下一行
                    for cut in (1, 2):
                        if len(g) > cut and tail.endswith(g[:cut]) and nxt.startswith(g[cut:]):
                            lines[-2] = tail[:-cut]
                            lines[-1] = g[:cut] + nxt
                            _fixed = True
                            break
                    if _fixed:
                        break
                if _fixed:
                    continue
        if lines and len(lines) >= 2 and len(lines[-1].strip()) <= 2 and len(lines[-2]) >= 3:
            prev = lines[-2]
            for mv in (2, 1):
                if len(prev) - mv >= 2:
                    lines[-2], lines[-1] = prev[:-mv], prev[-mv:] + lines[-1]
                    break
        if lines:
            lh = int(size * 1.32)
            if len(lines) * lh <= max_h:
                return font, size, lines
        size -= 4
    font = ImageFont.truetype(FONT, min_size)
    return font, min_size, wrap_by_width(text, font, max_w, 6) or [text]



# ══════════════════════════════════════════════════════════════════════════
# 背景主题 / 纹理 / 版式变体（2026-11-04 用户「视频质量还不达标，把背景和版式改了」）
#
# 原状：42 个画面共用同一张「深藏青渐变 + 等距网格」底图，且全部居中排版。
#       vision 核验结论：「典型 AIGC 一键生成视频的流水线模板，缺设计个性」。
# 改法：① 5 套主题色按内容语义分配（数据/政策/商业/技术/AI 各不相同）
#       ② 4 种纹理（网格/横纹/点阵/斜纹）轮换，避免同屏重复
#       ③ 4 种版式变体（居中/左对齐/上下分栏/大数字）按画面序号轮换
# ══════════════════════════════════════════════════════════════════════════

THEMES = {
    # name: (顶色, 底色, 纹理线色, 主强调色)  —— 2026-11-04 提亮：原色全网抑在 <60 明度，vision 判「沉闷扁平」
    "deep_grid":  ((18, 25, 44), (40, 54, 92), (58, 76, 124), (255, 200, 92)),
    "ink_wash":   ((26, 27, 33), (62, 62, 76), (86, 84, 104), (232, 210, 160)),
    "warm_slate": ((36, 28, 23), (78, 60, 47), (104, 82, 64), (255, 176, 96)),
    "teal_night": ((12, 32, 34), (30, 74, 76), (52, 100, 102), (120, 240, 210)),
    "plum_dusk":  ((30, 18, 36), (74, 42, 82), (96, 60, 104), (232, 160, 255)),
}

# 内容关键词 → 主题（按顺序命中即止；都没命中按轮换）
THEME_HINTS = [
    (("电", "千瓦", "负荷", "电网", "能源", "碳"), "teal_night"),
    (("融资", "利差", "债", "钱", "美元", "成本", "价格", "亿", "万亿"), "warm_slate"),
    (("政策", "监管", "峰会", "政府", "国家", "乌镇"), "ink_wash"),
    (("模型", "Token", "token", "参数", "GPU", "算力", "训练", "推理"), "plum_dusk"),
    (("数据", "曲线", "截", "占比", "涨", "跌", "排"), "deep_grid"),
]

TEXTURES = ("grid", "scanlines", "dots", "diagonal")
VARIANTS = ("center", "left", "split", "big_number")


THEME_ORDER = list(THEMES)


def pick_theme(text: str, idx: int) -> str:
    """严格按 seed 轮换。

    vision 实测教训：让内容关键词决定主题 → 全篇都在讲 Token/模型 → 连续 4 帧同一个紫色 →
    四帧里只有两套背景，等于没改。色系必须轮换保底，内容只影响纹理（见 texture_for）。
    """
    return THEME_ORDER[idx % len(THEME_ORDER)]


def texture_for(text: str, idx: int) -> str:
    """纹理由内容语义定，但保证与上一位不重复"""
    want = None
    if any(k in (text or "") for k in ("数据", "曲线", "占比", "排", "榜")):
        want = "grid"
    elif any(k in (text or "") for k in ("电", "算力", "能源", "负荷")):
        want = "scanlines"
    elif any(k in (text or "") for k in ("模型", "Token", "token", "参数", "训练")):
        want = "dots"
    # 内容想用的纹理只在「每隔 3 帧」生效一次，其余严格轮换 —— 否则全篇同一纹理
    base = TEXTURES[idx % len(TEXTURES)]
    return want if (want and idx % 3 == 0) else base


def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def draw_background(img, d, W, H, theme: str, texture: str, idx: int):
    """按主题铺渐变 + 按纹理画装饰层 + 角落光晕（打破纯平底）"""
    top, bot, line, acc = THEMES[theme]
    # ① 纵向渐变（保留原逐行画法：实测比 numpy 快 6 倍）
    for y in range(H):
        d.line([(0, y), (W, y)], fill=_lerp(top, bot, y / H))
    # ② 左下角/右上角柔光（拉出空间感，不是死平）
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    gd = ImageDraw.Draw(glow)
    r1 = int(min(W, H) * (0.55 if idx % 2 == 0 else 0.42))
    cx, cy = (int(W * 0.12), int(H * 0.88)) if idx % 2 == 0 else (int(W * 0.90), int(H * 0.14))
    for k in range(10, 0, -1):
        rr = r1 * k // 10
        gd.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                   fill=tuple(int(c * 0.10 * (11 - k) / 10) for c in acc))
    img.paste(Image.blend(img, Image.blend(img, glow, 0.55), 0.75), (0, 0))
    # ③ 纹理
    if texture == "grid":
        step = max(60, W // 16)
        for x in range(0, W, step):
            d.line([(x, 0), (x, H)], fill=line, width=1)
        for y in range(0, H, step):
            d.line([(0, y), (W, y)], fill=line, width=1)
    elif texture == "scanlines":
        for y in range(0, H, max(4, H // 180)):
            d.line([(0, y), (W, y)], fill=tuple(int(c * 0.55) for c in line), width=1)
    elif texture == "dots":
        step = max(44, W // 26)
        for x in range(0, W, step):
            for y in range(0, H, step):
                d.ellipse([x - 2, y - 2, x + 2, y + 2], fill=line)
    else:  # diagonal
        for x in range(-H, W, max(50, W // 18)):
            d.line([(x, H), (x + H, 0)], fill=tuple(int(c * 0.7) for c in line), width=1)


def draw_corner_marks(d, W, H, acc, k):
    """四角框标记：让画面有「构图」而不是「居中贴字」"""
    L, m = int(46 * k), int(40 * k)
    for (x0, y0, dx, dy) in ((m, m, 1, 1), (W - m, m, -1, 1), (m, H - m, 1, -1), (W - m, H - m, -1, -1)):
        d.line([(x0, y0), (x0 + dx * L, y0)], fill=tuple(int(c * 0.5) for c in acc), width=max(1, int(2 * k)))
        d.line([(x0, y0), (x0, y0 + dy * L)], fill=tuple(int(c * 0.5) for c in acc), width=max(1, int(2 * k)))



NUM_RE = re.compile(r"(\d[\d,\.]*\s*(?:万亿|亿|万|%|倍|周|元|个|家|条|年|月|日|秒|分钟)?)")


def draw_rich_text(d, xy, text, font, base_fill, num_fill, anchor="mm", k=1.0):
    """整行绘制，但把其中的数字段染成强调色（用户「大数字要有冲击力」）。

    逐段测量宽度再拼，保持原文顺序与间距；数字段额外加一条下划线强调。
    """
    parts = NUM_RE.split(text or "")
    if len(parts) <= 1:
        d.text(xy, text, fill=base_fill, font=font, anchor=anchor)
        return
    # 测量总宽
    widths = [d.textlength(pt, font=font) for pt in parts if pt]
    total = sum(widths)
    x, y = xy
    if anchor == "mm":
        x -= total / 2
    elif anchor == "lm":
        pass
    cx = x
    for pt, w in zip([q for q in parts if q], widths):
        is_num = bool(NUM_RE.fullmatch(pt))
        d.text((cx, y), pt, fill=(num_fill if is_num else base_fill), font=font, anchor="lm" if anchor == "lm" else "lm")
        if is_num:
            d.line([(cx + w * 0.04, y + font.size * 0.44), (cx + w * 0.92, y + font.size * 0.44)],
                   fill=tuple(int(c * 0.72) for c in num_fill), width=max(1, int(2 * k)))
        cx += w



# ══════════════════════════════════════════════════════════════════════════
# 视觉丰富层（2026-11-04 用户「可以再丰富一些」）
# 原状：纯文字 + 底纹，vision 判「动态 PPT，缺数据可视化与图形语言」。
# 补：① 语义图形（折线/柱状/环形）② 矢量图标 ③ 章节巨型序号水印
#    全部用 Pillow 直绘，不加依赖、不加内存，渲染耗时 <10ms/张。
# ══════════════════════════════════════════════════════════════════════════

def draw_icon(d, x, y, size, kind, color, w=None):
    """极简矢量图标（不依赖图标库）"""
    w = w or max(2, size // 9)
    if kind == "bolt":                     # 闪电（电/算力）
        d.polygon([(x + size * .55, y), (x + size * .15, y + size * .55),
                   (x + size * .45, y + size * .55), (x + size * .30, y + size),
                   (x + size * .80, y + size * .38), (x + size * .48, y + size * .38)],
                  outline=color, width=w)
    elif kind == "coin":                    # 钱（融资/成本）
        r = size * .38
        d.ellipse([x + size * .1, y + size * .1, x + size * .1 + 2 * r, y + size * .1 + 2 * r], outline=color, width=w)
        d.line([(x + size * .34, y + size * .2), (x + size * .34, y + size * .8)], fill=color, width=w)
        d.line([(x + size * .34, y + size * .2), (x + size * .6, y + size * .2)], fill=color, width=w)
        d.line([(x + size * .34, y + size * .47), (x + size * .58, y + size * .47)], fill=color, width=w)
    elif kind == "chip":                    # 芯片（模型/参数）
        d.rectangle([x + size * .22, y + size * .22, x + size * .78, y + size * .78], outline=color, width=w)
        d.rectangle([x + size * .38, y + size * .38, x + size * .62, y + size * .62], outline=color, width=w)
        for f in (.32, .5, .68):
            d.line([(x + size * f, y + size * .08), (x + size * f, y + size * .22)], fill=color, width=w)
            d.line([(x + size * f, y + size * .78), (x + size * f, y + size * .92)], fill=color, width=w)
    elif kind == "chart":                   # 图表（数据）
        for i, hh in enumerate((.35, .60, .45, .80)):
            bx = x + size * (.12 + i * .22)
            d.rectangle([bx, y + size * (1 - hh), bx + size * .15, y + size], outline=color, width=w)
    elif kind == "arrow_up":                # 上涨
        d.line([(x + size * .1, y + size * .85), (x + size * .85, y + size * .15)], fill=color, width=w * 2)
        d.polygon([(x + size * .85, y + size * .15), (x + size * .62, y + size * .18),
                   (x + size * .82, y + size * .40)], fill=color)
    elif kind == "doc":                     # 文档/政策
        d.rectangle([x + size * .2, y + size * .08, x + size * .8, y + size * .92], outline=color, width=w)
        for f in (.3, .48, .66):
            d.line([(x + size * .3, y + size * f), (x + size * .70, y + size * f)], fill=color, width=w)


def draw_viz(d, W, H, acc, k, text, seed):
    """按语义补图形：上升线 / 对比柱 / 环形占比 / 微型趋势（右下角，不抢主文案）"""
    t = text or ""
    box_w = int(W * 0.30)
    box_h = int(H * 0.26)
    ox, oy = int(W * 0.66), int(H * 0.60)
    dim = tuple(int(c * 0.55) for c in acc)
    hi = acc

    def rising():
        pts = []
        pts_x = 7
        import math as _m
        for i in range(pts_x):
            fx = ox + i * box_w / (pts_x - 1)
            base = oy + box_h * (0.86 - 0.62 * (i / (pts_x - 1))**0.8) - (12 if i % 2 else 0)
            pts.append((fx, base))
        for i in range(len(pts) - 1):
            d.line([pts[i], pts[i + 1]], fill=hi, width=max(2, int(4 * k)))
        for pt in pts:
            d.ellipse([pt[0] - 4 * k, pt[1] - 4 * k, pt[0] + 4 * k, pt[1] + 4 * k], fill=hi)

    def bars():
        vals = [0.42, 0.68, 0.55, 0.92]
        bw = box_w / 6.5
        for i, v in enumerate(vals):
            bx = ox + i * (bw + box_w * .05)
            top = oy + box_h * (1 - v)
            col = hi if v == max(vals) else dim
            d.rectangle([bx, top, bx + bw, oy + box_h], outline=col, width=max(2, int(3 * k)))
            d.rectangle([bx + 2, top + 2, bx + bw - 2, oy + box_h - 2], fill=tuple(int(c * 0.18) for c in col))

    def ring():
        cx, cy, r = ox + box_w * 0.5, oy + box_h * 0.5, min(box_w, box_h) * 0.36
        d.arc([cx - r, cy - r, cx + r, cy + r], 0, 360, fill=dim, width=max(4, int(7 * k)))
        d.arc([cx - r, cy - r, cx + r, cy + r], -90, 130, fill=hi, width=max(4, int(7 * k)))

    def spark():
        import math as _m
        pts = []
        for i in range(16):
            fx = ox + i * box_w / 15
            fy = oy + box_h * (0.55 - 0.30 * _m.sin(i / 2.4) - 0.04 * i / 15)
            pts.append((fx, fy))
        for i in range(len(pts) - 1):
            d.line([pts[i], pts[i + 1]], fill=dim if i % 3 else hi, width=max(1, int(3 * k)))

    has_excl = any(w in t for w in ("不等于", "对比", "vs", "VS", "而不是"))
    has_pct = any(w in t for w in ("%", "占比", "成", "份额"))
    has_up = any(w in t for w in ("涨", "增", "最高", "连续", "领先", "创", "升", "超"))
    if has_excl:
        bars()
    elif has_pct:
        ring()
    elif has_up:
        rising()
    else:
        spark()


def icon_for(text: str) -> str:
    t = text or ""
    if any(w in t for w in ("电", "千瓦", "负荷", "算力", "能源", "GPU")):
        return "bolt"
    if any(w in t for w in ("融资", "债", "利差", "钱", "成本", "价", "亿", "美元")):
        return "coin"
    if any(w in t for w in ("模型", "参数", "Token", "token", "芯片", "推理", "训练")):
        return "chip"
    if any(w in t for w in ("数据", "曲线", "排", "榜", "统计")):
        return "chart"
    if any(w in t for w in ("政策", "监管", "文件", "峰会", "报告")):
        return "doc"
    return "arrow_up"



def _deco_geometry(d, W, H, acc, k, seed):
    """纯几何装饰：斜切色块 + 平行细线组（不画任何像数据的图形）"""
    dim = tuple(int(c * 0.30) for c in acc)
    mid = tuple(int(c * 0.52) for c in acc)
    bx, by = int(W * 0.72), int(H * 0.56)
    bw, bh = int(W * 0.20), int(H * 0.30)
    if seed % 3 == 0:                      # 斜切块
        d.polygon([(bx, by + bh), (bx + bw * 0.55, by), (bx + bw, by + bh * 0.45), (bx + bw * 0.4, by + bh)],
                  outline=mid, width=max(2, int(3 * k)))
        d.polygon([(bx + bw * 0.12, by + bh * 0.72), (bx + bw * 0.42, by + bh * 0.22),
                   (bx + bw * 0.58, by + bh * 0.44), (bx + bw * 0.3, by + bh * 0.9)],
                  fill=dim)
    elif seed % 3 == 1:
        # ★原为「平行细线组」→ vision 判「仍像柱状图/瀑布图，冒充数据感」，改为圆点阵列（无坐标含义）
        for row in range(6):
            for col in range(4):
                px = bx + bw * (0.30 + col * 0.22)
                py = by + bh * (0.18 + row * 0.15)
                rr = max(2, int(4 * k))
                d.ellipse([px - rr, py - rr, px + rr, py + rr],
                          fill=mid if (row + col) % 3 == 0 else dim)
    else:                                  # 同心弧
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        for r in range(int(bh * 0.16), int(bh * 0.52), int(bh * 0.12)):
            d.arc([cx - r, cy - r, cx + r, cy + r], 200, 340, fill=mid, width=max(2, int(3 * k)))


# ★★[2026-12-07 血证] 生产标记清洗。
#   调用方把 label 拼成「开场 2/142」（= 章节名 + 分片序号），这个 label 同时被当
#   tag 渲染到画面左上角。实测抽帧：第3秒「开场 2/142」、第90秒「开场 38/142」，
#   观众看到的是「这视频还没做完」。
#   第 1315 行的老注释说明当年 vision 核验竖版时**发现过**这个标记（「第二部分 23/66」贴顶），
#   但只把它从贴顶位置往下挪了，标记本身一直留在画面上 —— 修了症状没修根因。
#   现在：剥掉「 N/M」序号；纯结构词（开场/片头/结尾）整条不显示；
#   有实义的章节名（如「成本对比」）保留，因为观众能从中获得定位感。
_STRUCT_TAGS = {"开场", "片头", "开头", "hook", "钩子", "开场白", "结尾", "结语", "尾声", "收尾"}


def _strip_prod_tag(t):
    """'开场 2/142' → ''  |  '第一部分 3/56' → '第一部分'  |  '成本对比 12/141' → '成本对比'"""
    s = str(t or "").strip()
    if not s:
        return ""
    s = re.sub(r"\s+\d+\s*/\s*\d+\s*$", "", s).strip()   # 剥掉尾部 " N/M"
    s = re.sub(r"\s+\d+\s*$", "", s).strip()             # 剥掉尾部孤立数字
    if not s or s.lower() in _STRUCT_TAGS:
        return ""
    return s


def render_slide(out_png, W, H, tag, title, sub, foot, brand, progress=None, badge=None,
                 variant=None, seed: int = 0, force_theme: str | None = None):
    # ★[2026-10-08 实测回退] 曾试改 numpy 向量化，**实测反而慢 6 倍**（0.016s → 0.094s ✗）
    #   ⇒ 逐像素 Pillow 的 d.line 本身极快，不是瓶颈。
    # ★[2026-11-04] 单一渐变+等距网格已换成「主题+纹理+光晕」，见 draw_background
    # ★[2026-12-07] 主题/纹理仍用**原始 tag** 做种子（否则每张卡配色集体漂移），
    #   但绘制只画清洗后的 tag。
    _raw_tag = tag or ""
    _disp_tag = _strip_prod_tag(_raw_tag)
    theme = force_theme or pick_theme(f"{_raw_tag}{title or ''}{sub or ''}", seed)
    texture = texture_for(f"{_raw_tag}{title or ''}{sub or ''}", seed)
    var = variant or VARIANTS[seed % len(VARIANTS)]
    img = Image.new("RGB", (W, H), THEMES[theme][0])
    d = ImageDraw.Draw(img)
    draw_background(img, d, W, H, theme, texture, seed)
    acc_theme = THEMES[theme][3]
    ACC = acc_theme            # 必须在 badge/tag 绘制之前赋值（曾 UnboundLocalError: line 536）

    k = W / 1280.0                      # 字号缩放基准
    vertical = H > W
    # ★[2026-10-13] 竖屏顶部安全区：抖音/视频号在手机上顶部有状态栏/刘海/灵动岛，约占屏高 5%
    #   （1080x1920 → 96px）。原布局把 tag/badge/brand/进度条都贴在最顶部 ⇒ 实机被遮
    #   （vision 核验竖版帧时发现「第二部分 23/66」贴顶）。**只对竖版下移，横版一行不动**（top_safe=0）。
    top_safe = int(H * 0.05) if vertical else 0
    tag_size = max(20, int(27 * k))
    ft_tag = ImageFont.truetype(FONT, tag_size)
    if _disp_tag:
        d.text((int(68 * k), top_safe + int(40 * k)), _disp_tag, fill=tuple(min(255, int(c * 0.85 + 75)) for c in acc_theme), font=ft_tag)
    if badge:                           # ★前 3 秒钩子类型标签（2026-10-13）
        ft_badge = ImageFont.truetype(FONT, max(20, int(30 * k)))
        bx, by = int(68 * k), top_safe + int(40 * k) + tag_size + int(20 * k)
        bb = d.textbbox((bx, by), badge, font=ft_badge)
        d.rectangle([bb[0] - int(10 * k), bb[1] - int(6 * k), bb[2] + int(10 * k), bb[3] + int(6 * k)],
                    outline=ACC, width=max(2, int(3 * k)))
        d.text((bx, by), badge, fill=ACC, font=ft_badge)
    ft_title = None
    draw_corner_marks(d, W, H, ACC, k)

    # ★视觉丰富层（2026-11-04 二次修正）
    #   第一版画了折线/柱状/环形 → vision 判「无坐标、无来源、冒充真实数据，削弱专业感」。
    #   金融/科技内容里假图表是减分项，全部改成不冒充数据的几何装饰。
    if len(title or "") > 6:
        _deco_geometry(d, W, H, ACC, k, seed)
    draw_icon(d, int(W * 0.885), int(H * 0.135), int(52 * k), icon_for(f"{title}{sub or ''}"), ACC)
    if seed > 0:
        try:
            ft_big = ImageFont.truetype(FONT, int(H * 0.52))
            d.text((int(W * 0.94), int(H * 0.90)), str(seed), fill=tuple(int(c * 0.15) for c in ACC),
                   font=ft_big, anchor="rs")
        except Exception:
            pass

    # ── 版式变体（2026-11-04 全部居中 = 模板感；改为 4 变体按 seed 轮换）──
    def _digits(t):
        m = re.search(r"(\d[\d,\.]*\s*(?:万亿|亿|万|%|周|倍|元|个|家|条|年|月|日)?)", t or "")
        return (m.group(1).strip() if m else None), (re.sub(r"\s+", "", t or "").replace(m.group(1), "").strip("，。,;；:：") if m else (t or ""))

    if sub or foot:
        # ══════ 章节卡 ══════
        _num, _rest = _digits(title)
        if var == "big_number" and _num and len(str(_num)) <= 10:
            # 章节卡也支持大数字版式：数字占视觉中心，说明文字退到下方
            fs = int(H * 0.20) if not vertical else int(H * 0.12)
            try:
                ft_num = ImageFont.truetype(FONT, fs)
            except Exception:
                ft_num = ImageFont.truetype(FONT, max(40, int(84 * k)))
            ny = int(H * 0.38)
            d.text((W // 2, ny), _num, fill=ACC, font=ft_num, anchor="mm")
            if _rest:
                ft_r, rsize, rlines = fit_text(_rest, int(W * 0.80), int(H * 0.16), int(52 * k), int(26 * k))
                for i, ln in enumerate(rlines):
                    d.text((W // 2, ny + fs // 2 + int(50 * k) + i * int(rsize * 1.34)),
                           ln, fill=TXT_MAIN, font=ft_r, anchor="mm")
            if sub and sub != _rest:
                ft_s2, s2, s2l = fit_text(sub, int(W * 0.76), int(H * 0.12), int(38 * k), int(24 * k))
                for i, ln in enumerate(s2l):
                    d.text((W // 2, int(H * 0.76) + i * int(s2 * 1.32)), ln, fill=TXT_SUB, font=ft_s2, anchor="mm")
        elif var == "left":
            # 左对齐：左侧竖色条 + 文字整体左移，留白在右
            bar_x, top_y = int(W * 0.085), int(H * 0.28)       # 统一基准线
            max_w = int(W * 0.74)
            ft_title, size, lines = fit_text(title, max_w, int(H * 0.32), int(78 * k), int(28 * k))
            lh = int(size * 1.32)
            d.rectangle([bar_x - int(26 * k), top_y, bar_x - int(16 * k), top_y + len(lines) * lh], fill=ACC)
            for i, ln in enumerate(lines):
                draw_rich_text(d, (bar_x, top_y + i * lh), ln, ft_title, TXT_MAIN, ACC, anchor="lm", k=k)
            if sub:
                ft_sub, ssize, slines = fit_text(sub, max_w, int(H * 0.14), int(42 * k), int(24 * k))
                for i, ln in enumerate(slines):
                    d.text((bar_x, top_y + len(lines) * lh + int(40 * k) + i * int(ssize * 1.34)),
                           ln, fill=ACC, font=ft_sub, anchor="lm")
        elif var == "split":
            # 上下分栏：上半标题、中间一条横线、下半副标题（信息层次最强）
            max_w = int(W * 0.82)
            ft_title, size, lines = fit_text(title, max_w, int(H * 0.26), int(76 * k), int(28 * k))
            lh = int(size * 1.3)
            y0 = int(H * 0.28) - (len(lines) * lh) // 2       # 统一基准线
            for i, ln in enumerate(lines):
                draw_rich_text(d, (W // 2, y0 + i * lh), ln, ft_title, TXT_MAIN, ACC, anchor="mm", k=k)
            ly = int(H * 0.46)
            d.line([(int(W * 0.30), ly), (int(W * 0.70), ly)], fill=ACC, width=max(2, int(3 * k)))
            if sub:
                ft_sub, ssize, slines = fit_text(sub, int(W * 0.76), int(H * 0.16), int(40 * k), int(20 * k))
                for i, ln in enumerate(slines):
                    d.text((W // 2, ly + int(46 * k) + i * int(ssize * 1.36)), ln, fill=ACC, font=ft_sub, anchor="mm")
        else:
            # center（原样式，加一道装饰竖线破对称）
            max_w = int(W * 0.86)
            ft_title, size, lines = fit_text(title, max_w, int(H * 0.34), int(84 * k), int(30 * k))
            lh = int(size * 1.34)
            y0 = int(H * 0.28) - (len(lines) * lh) // 2       # 统一基准线（原 0.34，与 left/split 不一致）
            for i, ln in enumerate(lines):
                draw_rich_text(d, (W // 2, y0 + i * lh), ln, ft_title, TXT_MAIN, ACC, anchor="mm", k=k)
            d.rectangle([W // 2 - int(4 * k), y0 - int(34 * k), W // 2 + int(4 * k), y0 - int(10 * k)], fill=ACC)
            if sub:
                ft_sub, ssize, slines = fit_text(sub, max_w, int(H * 0.12), int(44 * k), int(26 * k))
                sy = int(H * 0.62)
                for i, ln in enumerate(slines):
                    d.text((W // 2, sy + i * int(ssize * 1.35)), ln, fill=ACC, font=ft_sub, anchor="mm")
        if foot:
            ft_foot = ImageFont.truetype(FONT, max(20, int(32 * k)))
            d.text((W // 2, int(H * 0.80)), foot, fill=TXT_SUB, font=ft_foot, anchor="mm")
    else:
        # ══════ 大字卡（一句一屏）══════
        if vertical:
            max_w, max_h = int(W * 0.88), int(H * 0.40)
            base, minsz = int(112 * k), int(44 * k)
        else:
            max_w, max_h = int(W * 0.84), int(H * 0.44)
            base, minsz = int(84 * k), int(26 * k)

        num, rest = _digits(title)
        if var == "big_number" and num and len(str(num)) <= 10:
            # 大数字卡：数字超大、说明文字退到下方小字（数据类画面最抓眼）
            fnum_size = int(H * 0.30) if not vertical else int(H * 0.16)
            try:
                ft_num = ImageFont.truetype(FONT, fnum_size)
            except Exception:
                ft_num, fnum_size = fit_text(num, int(W * 0.7), int(H * 0.34), fnum_size, 40)[:2]
            ny = int(H * (0.44 if not vertical else 0.42))
            d.text((W // 2, ny), num, fill=ACC, font=ft_num, anchor="mm")
            if rest:
                ft_r, rsize, rlines = fit_text(rest, int(W * 0.76), int(H * 0.18), int(46 * k), int(24 * k))
                for i, ln in enumerate(rlines):
                    d.text((W // 2, ny + fnum_size // 2 + int(56 * k) + i * int(rsize * 1.34)),
                           ln, fill=TXT_MAIN, font=ft_r, anchor="mm")
        elif var == "left":
            bar_x = int(W * 0.10)
            ft_title, size, lines = fit_text(title, int(W * 0.78), max_h, base, minsz)
            lh = int(size * 1.34)
            y0 = int(H * (0.44 if vertical else 0.46)) - (len(lines) * lh) // 2   # 统一基准线
            d.rectangle([bar_x - int(30 * k), y0 + int(lh * 0.18), bar_x - int(18 * k), y0 + len(lines) * lh - int(lh * 0.18)], fill=ACC)
            for i, ln in enumerate(lines):
                draw_rich_text(d, (bar_x, y0 + i * lh), ln, ft_title, TXT_MAIN, ACC, anchor="lm", k=k)
        else:
            ft_title, size, lines = fit_text(title, max_w, max_h, base, minsz)
            lh = int(size * 1.36)
            y0 = int(H * (0.42 if vertical else 0.46)) - (len(lines) * lh) // 2   # 统一基准线
            for i, ln in enumerate(lines):
                draw_rich_text(d, (W // 2, y0 + i * lh), ln, ft_title, TXT_MAIN, ACC, anchor="mm", k=k)
            d.rectangle([W // 2 - int(60 * k), y0 + len(lines) * lh + int(26 * k),
                         W // 2 + int(60 * k), y0 + len(lines) * lh + int(30 * k)], fill=ACC)

    # 进度条走最顶部：竖版平台（抖音/快手/视频号）的底部 15% 与右侧 15% 会被 UI 遮挡，
    # 放底部等于白画。
    if progress is not None:
        d.rectangle([0, top_safe, int(W * progress), top_safe + max(6, int(H * 0.005))], fill=ACC)
    if brand:                           # 水印放左上角 tag 下方（避开平台 UI）；有钩子标签时继续下移
        ft_b = ImageFont.truetype(FONT, max(18, int(26 * k)))
        byy = top_safe + int(40 * k) + tag_size + int(14 * k) + (int(72 * k) if badge else 0)
        d.text((int(68 * k), byy), brand, fill=(146, 158, 186), font=ft_b)
    img.save(out_png)
    return True


def _rounded_paste(canvas, img_path, box, radius, border=ACCENT, border_w=3, shadow=True,
                   mode="contain", pad_bg=(24, 30, 54)):
    """把图片按 box 圆角贴到 canvas 上，带描边和落地投影。box = (x, y, w, h)
    mode="contain"（默认）：完整显示不裁切，空出来的地方填 pad_bg —— 网页截图必须用这个，
                              cover 会把右侧文字裁断（实测「基于Op…」）。
    mode="cover"：裁切填满，适合纯照片。
    """
    x, y, w, h = [int(v) for v in box]
    try:
        src = Image.open(img_path).convert("RGB")
    except Exception:
        return False

    sw, sh = src.size
    if mode == "cover":
        scale = max(w / sw, h / sh)
    else:
        scale = min(w / sw, h / sh)
    nw, nh = max(1, int(sw * scale + 0.5)), max(1, int(sh * scale + 0.5))
    src = src.resize((nw, nh), Image.LANCZOS)

    tile = Image.new("RGB", (w, h), pad_bg)
    tile.paste(src, ((w - nw) // 2, (h - nh) // 2))

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)

    if shadow:
        sh_img = Image.new("RGBA", (w + 60, h + 60), (0, 0, 0, 0))
        ImageDraw.Draw(sh_img).rounded_rectangle(
            [30, 38, 30 + w, 38 + h], radius=radius, fill=(0, 0, 0, 105))
        sh_img = sh_img.filter(ImageFilter.GaussianBlur(16))
        canvas.paste(Image.new("RGB", sh_img.size, (0, 0, 0)),
                     (x - 30, y - 30), sh_img.split()[3])

    canvas.paste(tile, (x, y), mask)
    if border_w > 0:
        ImageDraw.Draw(canvas).rounded_rectangle(
            [x, y, x + w - 1, y + h - 1], radius=radius,
            outline=border, width=border_w)
    return True


def _fmt_pubdate(s):
    """把各种日期写法统一成 MM-DD HH:MM，不截断出半截字"""
    s = str(s or "").strip()
    if not s:
        return ""
    m = re.search(r'(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?(?:[T ](\d{1,2}):(\d{2}))?', s)
    if m:
        mo, dd = int(m.group(2)), int(m.group(3))
        hh = f" {int(m.group(4)):02d}:{m.group(5)}" if m.group(4) else ""
        return f"{mo:02d}-{dd:02d}{hh}"
    return s[:16]


def _wrap_cn(text, font, max_w, max_lines=6):
    """中文按语义块折行：优先在标点/空格处断开，实在没有才硬切。
    返回 (lines, hardcut) —— hardcut=True 表示发生了词语硬切，调用方应继续缩字号。
    """
    NO_HEAD = "，。、；：？！）》」』%,.;:?!)]}"
    NO_TAIL = "（《「『([{"
    tokens, buf = [], ""
    for ch in text:
        buf += ch
        if ch in "，。、；：？！,.;:?!）)】》」" or ch == " ":
            tokens.append(buf); buf = ""
    if buf:
        tokens.append(buf)

    lines, cur, hardcut = [], "", False
    for tk in tokens:
        trial = cur + tk
        if font.getlength(trial) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur.rstrip())
            # 单块本身超宽 → 只能硬切（记录，让调用方缩字号避免）
            while font.getlength(tk) > max_w:
                hardcut = True
                lo = 1
                while lo < len(tk) and font.getlength(tk[:lo + 1]) <= max_w:
                    lo += 1
                lines.append(tk[:lo])
                tk = tk[lo:]
            cur = tk
    if cur.strip():
        lines.append(cur.rstrip())
    fixed = []
    for ln in lines:
        if fixed and ln and ln[0] in NO_HEAD:
            fixed[-1] += ln[0]; ln = ln[1:]
        if fixed and fixed[-1] and fixed[-1][-1] in NO_TAIL:
            ln = fixed[-1][-1] + ln; fixed[-1] = fixed[-1][:-1]
        if ln.strip():
            fixed.append(ln)
    return (fixed if fixed else [text]), hardcut


def _fit_cn(text, max_w, max_h, base_size, min_size, max_lines=6):
    """字号自适应 + 语义折行。**一旦发生词语硬切就继续缩字号**，
    宁可字小也不拆词（「逆回购操 / 作量」这种在中文排版里是硬伤）。
    """
    size = base_size
    while size >= min_size:
        font = ImageFont.truetype(FONT, size)
        lines, hardcut = _wrap_cn(text, font, max_w)
        if (not hardcut) and len(lines) <= max_lines and len(lines) * size * 1.32 <= max_h:
            return font, size, lines
        size = int(size * 0.93)
    font = ImageFont.truetype(FONT, min_size)
    lines, _ = _wrap_cn(text, font, max_w)
    return font, min_size, lines[:max_lines]


def render_news_slide(out_png, W, H, tag, title, sub, foot, brand,
                      img_path=None, progress=None, badge=None, source=""):
    """图卡：一张资讯配图 + 来源条 + 标题，解决「全程纯文字太单一」。
    竖版：上图下字（图占 37%，避开平台底部 UI）
    横版：左图右文
    """
    img = Image.new("RGB", (W, H), BG_TOP)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)],
               fill=(int(BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * t),
                     int(BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * t),
                     int(BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * t)))
    step = max(60, W // 16)
    for x in range(0, W, step):
        d.line([(x, 0), (x, H)], fill=GRID, width=1)
    for y in range(0, H, step):
        d.line([(0, y), (W, y)], fill=GRID, width=1)

    k = W / 1280.0
    vertical = H > W
    top_safe = int(H * 0.05) if vertical else 0
    tag_size = max(20, int(27 * k))
    ft_tag = ImageFont.truetype(FONT, tag_size)
    _dt = _strip_prod_tag(tag)
    if _dt:
        # ★[2026-12-07] 这里原来写的是 acc_theme —— 但本函数是**模块级独立函数**，
        #   取不到 render_slide 内的局部变量 acc_theme（同一陷阱 2026-11-09 在第 320 行踩过，
        #   当时也留了注释）。只要 tag 非空就会 NameError。改用模块级 ACCENT。
        d.text((int(68 * k), top_safe + int(40 * k)), _dt, fill=tuple(min(255, int(c * 0.85 + 75)) for c in ACCENT), font=ft_tag)
    if badge:
        ft_badge = ImageFont.truetype(FONT, max(20, int(30 * k)))
        bx, by = int(68 * k), top_safe + int(40 * k) + tag_size + int(20 * k)
        bb = d.textbbox((bx, by), badge, font=ft_badge)
        d.rectangle([bb[0] - int(10 * k), bb[1] - int(6 * k), bb[2] + int(10 * k), bb[3] + int(6 * k)],
                    outline=ACC, width=max(2, int(3 * k)))
        d.text((bx, by), badge, fill=ACC, font=ft_badge)

    placed = False
    if vertical:
        iw = int(W * 0.86)
        ih = int(iw * 0.66)                      # 图卡加高，压掉下方空白
        ix, iy = (W - iw) // 2, top_safe + int(H * 0.10)
        if img_path:
            placed = _rounded_paste(img, img_path, (ix, iy, iw, ih),
                                    radius=int(iw * 0.045), border=ACCENT, border_w=3)
        if not placed:                            # 无图 → 画一个占位框（不让版面塌）
            d.rounded_rectangle([ix, iy, ix + iw, iy + ih], radius=int(iw * 0.045),
                                fill=(28, 34, 62), outline=(64, 78, 112), width=2)
            ft_ph = ImageFont.truetype(FONT, max(20, int(34 * k)))
            d.text((ix + iw // 2, iy + ih // 2), "资料画面", fill=(96, 110, 142),
                   font=ft_ph, anchor="mm")
        cursor = iy + ih + int(46 * k)

        if source:                                # 来源条：小圆点 + 媒体 · 时间
            ft_src = ImageFont.truetype(FONT, max(17, int(26 * k)))
            d.ellipse([ix, cursor + int(6 * k), ix + int(13 * k), cursor + int(19 * k)], fill=ACCENT)
            d.text((ix + int(26 * k), cursor), source, fill=(150, 170, 205), font=ft_src)
            cursor += int(58 * k)

        max_w = int(W * 0.86)
        ft_title, size, lines = _fit_cn(title, max_w, int(H * 0.245),
                                         int(76 * k), int(30 * k))
        lh = int(size * 1.32)
        for i, ln in enumerate(lines[:6]):
            d.text((ix, cursor + i * lh), ln, fill=TXT_MAIN, font=ft_title)
        cursor += len(lines[:6]) * lh + int(30 * k)
        d.rectangle([ix, cursor, ix + int(110 * k), cursor + max(4, int(6 * k))], fill=ACCENT)
        cursor += int(34 * k)
        if sub:
            ft_sub, _, slines = _fit_cn(sub, max_w, int(H * 0.085), int(40 * k), int(24 * k))
            show = slines[:2]
            if len(slines) > 2:                       # 超 2 行加省略号，不留半截话
                show[-1] = show[-1].rstrip("，。、,.") + "…"
            for i, ln in enumerate(show):
                d.text((ix, cursor + i * int(int(40 * k) * 1.34)), ln, fill=ACCENT, font=ft_sub)
        if foot:
            ft_foot = ImageFont.truetype(FONT, max(20, int(32 * k)))
            d.text((ix, H - top_safe - int(70 * k)), foot, fill=TXT_SUB, font=ft_foot)
    else:
        iw = int(W * 0.42)
        ih = int(iw * 0.66)
        ix, iy = int(W * 0.06), int(H * 0.20)
        if img_path:
            placed = _rounded_paste(img, img_path, (ix, iy, iw, ih),
                                    radius=int(iw * 0.04), border=ACCENT, border_w=3)
        if not placed:
            d.rounded_rectangle([ix, iy, ix + iw, iy + ih], radius=int(iw * 0.04),
                                fill=(28, 34, 62), outline=(64, 78, 112), width=2)
            ft_ph = ImageFont.truetype(FONT, max(20, int(30 * k)))
            d.text((ix + iw // 2, iy + ih // 2), "资料画面", fill=(96, 110, 142),
                   font=ft_ph, anchor="mm")
        tx = ix + iw + int(56 * k)
        tw = W - tx - int(W * 0.06)
        cursor = iy
        if source:
            ft_src = ImageFont.truetype(FONT, max(16, int(24 * k)))
            d.ellipse([tx, cursor + int(5 * k), tx + int(12 * k), cursor + int(17 * k)], fill=ACCENT)
            d.text((tx + int(24 * k), cursor), source, fill=(150, 170, 205), font=ft_src)
            cursor += int(52 * k)
        ft_title, size, lines = _fit_cn(title, tw, int(H * 0.34), int(64 * k), int(26 * k))
        lh = int(size * 1.30)
        for i, ln in enumerate(lines[:6]):
            d.text((tx, cursor + i * lh), ln, fill=TXT_MAIN, font=ft_title)
        cursor += len(lines[:6]) * lh + int(26 * k)
        d.rectangle([tx, cursor, tx + int(100 * k), cursor + max(4, int(5 * k))], fill=ACCENT)
        cursor += int(30 * k)
        if sub:
            ft_sub, _, slines = _fit_cn(sub, tw, int(H * 0.14), int(36 * k), int(22 * k))
            for i, ln in enumerate(slines[:2]):
                d.text((tx, cursor + i * int(int(36 * k) * 1.32)), ln, fill=ACCENT, font=ft_sub)
        if foot:
            ft_foot = ImageFont.truetype(FONT, max(15, int(24 * k)))
            d.text((tx, H - int(78 * k)), foot, fill=TXT_SUB, font=ft_foot)

    if progress is not None:
        d.rectangle([0, top_safe, int(W * progress), top_safe + max(6, int(H * 0.005))], fill=ACC)
    if brand:
        ft_b = ImageFont.truetype(FONT, max(18, int(26 * k)))
        byy = top_safe + int(40 * k) + tag_size + int(14 * k) + (int(72 * k) if badge else 0)
        d.text((int(68 * k), byy), brand, fill=(146, 158, 186), font=ft_b)
    img.save(out_png)
    return True


# ---------------------------------------------------------------- TTS

def clean_text(t):
    t = re.sub(r"\*\*|__|`", "", t)
    t = t.replace("——", "，").replace("…", "。")
    return t


def split_for_tts(text, max_chars):
    if len(text) <= max_chars:
        return [text]
    parts = re.split(r"(?<=[，。！？!?；;：:])", text)
    out, cur = [], ""
    for p in parts:
        if len(cur) + len(p) > max_chars and cur:
            out.append(cur)
            cur = p
        else:
            cur += p
    if cur.strip():
        out.append(cur)
    return [c for c in out if c.strip()]


async def _tts_save(text, out_mp3, voice, rate, pitch):
    """把文本合成到 out_mp3 —— 代理优先、直连兜底。
    ★[2026-10-13 实测] edge-tts 直连 wss://speech.platform.bing.com 返回
      403 Invalid response status，而该库**不读 http(s)_proxy 环境变量** ⇒
      必须在 Communicate 上显式传 proxy 才能通过代理出网。两级尝试让境内/境外网络都可用。
    """
    errs = []
    cands = [_TTS_PROXY, None] if _TTS_PROXY else [None]
    for px in cands:
        try:
            kw = {"proxy": px} if px else {}
            await asyncio.wait_for(
                edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, **kw).save(out_mp3),
                timeout=40)
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > MIN_MP3_BYTES:
                return True
        except Exception as e:
            errs.append(f"{px or 'direct'}: {str(e)[:60]}")
    raise RuntimeError("; ".join(errs)[:200])


async def _tts_one(text, out_mp3, voice, rate, pitch):
    await _tts_save(text, out_mp3, voice, rate, pitch)


# TTS 音频有效性门槛（2026-11-04 修 bug）
# 原用 size>800 判断缓存命中：800 字节≈0.1 秒残片，正常段 12-20KB。
# edge-tts 并发时偶发返回不完整文件，残片被当命中 → 344 段复用残片 → 14.5 分钟的稿子成片只有 4 分钟。
MIN_MP3_BYTES = 4000      # 低于 4KB 一律视为无效，重新合成
MIN_MP3_DUR = 0.6         # 低于 0.6 秒视为无效（正常一句 1.5-4 秒）


def tts(text, out_mp3, voice, rate, pitch, retries=3):
    text = clean_text(text)
    for i in range(retries):
        try:
            asyncio.run(_tts_one(text, out_mp3, voice, rate, pitch))
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > MIN_MP3_BYTES:
                return True
        except Exception as e:
            print(f"    ⚠️ TTS 第{i+1}次失败: {str(e)[:80]}")
        time.sleep(1.5 + i * 1.5)
    return False


async def _tts_batch(pairs, voice, rate, pitch, conc=6):
    """批量并发合成（2026-10-08 新增）
    ★ 为什么: 原实现是**逐段串行** —— 每段一次 edge-tts 网络请求 + 一次 asyncio.run，
      53 段 × 5-10s ⇒ **5-10 分钟**，是整条发布链路的最大瓶颈（实测视频生成共 30 分钟）。
      edge-tts 是纯网络 IO，无本地算力占用 ⇒ 并发 6 路安全且收益最大。
    pairs: [(text, out_mp3), ...] ⇒ 返回 [bool, ...]（顺序与输入一致）"""
    sem = asyncio.Semaphore(conc)

    async def one(text, out):
        async with sem:
            for _ in range(3):
                try:
                    if await _tts_save(text, out, voice, rate, pitch):
                        return True
                except Exception:
                    pass
                await asyncio.sleep(1.5)
            return False

    return await asyncio.gather(*[one(t, o) for t, o in pairs])


def _tts_cache_key(text, voice, rate, pitch):
    """TTS 缓存文件名 —— **必须**把 voice/rate/pitch 并入哈希。

    ★[2026-10-16 实测踩坑] 原实现只用 `sha1(text)`：把 --rate 从 +25% 提到 +40% 重渲同一稿，
      缓存全部命中 ⇒ 直接复用旧音频，成片时长一模一样（197s），**语速调整被静默吞掉**。
      把音色与语速/音调并入键后，改语速即换新文件、旧文件也不再误命中。
    """
    sig = f"{voice}|{rate}|{pitch}|{text}"
    return f"c_{hashlib.sha1(sig.encode('utf-8')).hexdigest()[:16]}.mp3"


def tts_prebatch(seg_texts, voice, rate, pitch, conc=6, tmpdir=None):
    """给定待合成**文本列表** ⇒ 并发预热。
    ★ 路径规则必须与主循环一致（c_<sha1前16>.mp3），否则预热写了也没人命中 ✗
    ★[2026-10-08 修复] 曾错写成「直接传文本列表给 _tts_batch」⇒ 内部按 (text, path) 解包
      报 "too many values to unpack" ✗ —— 接口不一致是我引入的 bug，已在本地实测修正。

    ★[2026-12-05 新增 IndexTTS 分支] 设 VOICE_TTS_ENGINE=indextts 时，整篇句子一次性送
      Modal A100 批量合成（冷启动 3-4 分钟，逐句调等于灾难），回本地后转 mp3 并**改名到
      与 edge 完全相同的缓存键** —— 这样主循环一行都不用改，缓存命中即用。
      合成失败的句子不写缓存，主循环会自然回退到 edge-tts。
    """
    if (os.environ.get("VOICE_TTS_ENGINE", "edge") or "").lower() == "indextts":
        try:
            import indextts_bridge
            mapping = indextts_bridge.batch_synth(seg_texts)
            done = 0
            for _t, _src in (mapping or {}).items():
                _dst = os.path.join(tmpdir, _tts_cache_key(_t, voice, rate, pitch))
                if _src and os.path.exists(_src):
                    shutil.copyfile(_src, _dst)
                    done += 1
            print(f"  🎙 IndexTTS 缓存就绪 {done}/{len(seg_texts)} 句"
                  f"（其余回退 edge）", flush=True)
            if done:
                return [True] * len(seg_texts)
        except Exception as _e:
            print(f"  ⚠️ IndexTTS 批量失败，整篇回退 edge-tts: {str(_e)[:120]}", flush=True)

    import hashlib as _hl
    pairs = []
    for _t in seg_texts:
        pairs.append((_t, os.path.join(tmpdir, _tts_cache_key(_t, voice, rate, pitch))))
    return asyncio.run(_tts_batch(pairs, voice, rate, pitch, conc))


def _clip(s, n):
    """截断到 n 字以内，且**不在词中间断**。
    ★[2026-10-13 实测] 原实现是裸 `s[:n]`：幻灯片副标题出现「…星标三万两千七百六十六，f」
      —— 把 fork 切断，画面留一个孤零零的字母。截断一律退到最近的标点/空格后。"""
    s = (s or "").strip()
    if len(s) <= n:
        return s
    cut = s[:n]
    for i in range(len(cut) - 1, max(0, n - 10) - 1, -1):
        if cut[i] in "，。！？；：、）」』】…— 　 ":
            return cut[:i + 1].rstrip()
    while cut and cut[-1].isalnum() and len(cut) > max(1, n - 8):
        cut = cut[:-1]
    return cut.rstrip()


def audio_dur(path):
    r = subprocess.run([FFMPEG, "-i", path], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.5


# ---------------------------------------------------------------- 字幕

def ts(t):
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


_NUMCH = "0123456789.,%$"
_PUNCT_END = "，。！？；：、）」』】》…— 　"


def _wordish(c):
    """「词内字符」判定 —— ASCII 字母/数字/常见数值连接符。

    [2026-09-23 FIX] 旧版只把 `_NUMCH`（数字+逗号点号）当受保护字符，导致**英文单词被劈开**：
    实测出现 `五十六万toke` + `n`、`"Cloudf` + `lare 已经支持`。英文标识符（token / Cloudflare /
    HNSW 这类）被劈开比数字腰斩更显眼，字幕上是硬伤。改为字母数字一律不在此处断开。
    """
    return bool(c) and c.isascii() and (c.isalnum() or c in "._%,$-/")


try:                                # 词边界用，缺了自动降级（见 _bad_cut_positions）
    import jieba as _jieba
    _jieba.setLogLevel(60)
except Exception:
    _jieba = None

# ★[2026-11-18 用户反馈：竖版 chunk 字幕把「模型」劈成「视频模 / 型」]
#   旧 wrap_subs 只保护 ASCII 字母数字，中文一律按 per 字硬切 ⇒ 中文词被腰斩是常态，
#   在竖版 66px 大字上一眼就看见。下表是 jieba 缺位时的兜底禁断词（2 字以上词一律不许内部断）。
_NOBREAK_CN = (
    "扩散模型", "教学图", "红点阵", "鸡蛋盒", "模型", "视频", "扩散", "鸡蛋", "编号",
    "数据", "训练", "同框", "阈值", "边界", "计数", "布局", "质感", "氛围", "风格",
    "画面", "图像", "像素", "概率", "反直觉", "人物", "内容", "生成", "识别",
)


def _bad_cut_positions(text):
    """返回**不可作为切点**的下标集合（切点在 i 表示本行末尾为 text[i-1]）。

    ① ASCII 字母/数字串内部不可断（token / Cloudflare / 2,980）；
    ② 中文词内部不可断 —— 有 jieba 走分词边界，没有就用 _NOBREAK_CN 兜底；
    ③ 两者取并集，宁可少切一个字，不劈词。
    """
    bad, n, i = set(), len(text), 0
    while i < n:                                  # ① 英文/数字串
        if _wordish(text[i]):
            j = i
            while j < n and _wordish(text[j]):
                j += 1
            bad.update(range(i + 1, j))
            i = j
        else:
            i += 1
    if _jieba is not None:                        # ② jieba 词边界
        try:
            for _w, s, e in _jieba.tokenize(text):
                bad.update(range(s + 1, e))
        except Exception:
            pass
    for w in _NOBREAK_CN:                         # ② 兜底词表（与 jieba 取并集）
        s = text.find(w)
        while s >= 0:
            bad.update(range(s + 1, s + len(w)))
            s = text.find(w, s + 1)
    return bad


def wrap_subs(text, per):
    """按 per 字折行：不在数字/英文/中文词内部断开，也不留孤字行。

    [2026-09-22 FIX] 旧版 `"\\N".join(t[i:i+per] ...)` 按固定宽度硬切，把
    2,980 切成 "2，9"+"80"、0.0004 切成 "0.000"+"4" —— 对一篇通篇讲数字的视频是硬伤。
    [2026-11-18 FIX] 中文同样不许腰斩（"视频模 / 型"），且行尾行首不得只剩单字。
      优先级：标点后 > 词边界内最靠近 per 的位置 > 硬切（词本身比 per 还长时的唯一出路）。
    """
    n = len(text)
    bad = _bad_cut_positions(text)
    lines, pos = [], 0
    while n - pos > per:
        cut = pos + per
        floor = max(pos + 2, pos + per // 2)
        chosen = None
        for j in range(cut, max(floor, cut - 8), -1):   # ① 优先落在标点之后
            if text[j - 1] in _PUNCT_END:
                chosen = j
                break
        if chosen is None:                              # ② 退回最近的合法词边界
            for j in range(cut, floor, -1):
                if j not in bad:
                    chosen = j
                    break
        if chosen is None:
            chosen = cut                                # ③ 兜底：整句是个超长词
        # ★[2026-11-18] 标点归前不归后：切点正好落在标点上时把标点并进本行，
        #   否则会出现「训练数据里的鸡蛋盒 / ，基本都是12格。」这种行首标点（比断词更难看）。
        while chosen < n and text[chosen] in _PUNCT_END and (chosen - pos) < per + 2:
            chosen += 1
        if n - chosen == 1:                             # ④ 下一行不得只剩 1 字
            if text[chosen] in _PUNCT_END and (n - pos) <= per + 2:
                chosen = n                              # 末尾就一个标点 ⇒ 并入本行
            else:
                for j in range(chosen - 1, floor, -1):
                    if j not in bad:
                        chosen = j
                        break
        if chosen - pos <= 1:                           # ⑤ 本行不得只剩 1 字
            for j in range(chosen + 1, min(n, pos + per + 3)):
                if j not in bad:
                    chosen = j
                    break
        lines.append(text[pos:chosen])
        pos = chosen
    if pos < n:
        lines.append(text[pos:])
    return "\\N".join(lines)


def fit_subs(text, W, H, base_fs, max_lines=2):
    """★[2026-10-08] 自适应折行：**保证每屏字幕不超过 max_lines 排**。
    ★ 为什么: 原实现 per 固定为 `W*0.88/fs`（1080p 下 25 字/排，无行数上限），
      超过 75 字的句子会折成 3 排 —— 实测用 vision 读 30 秒处的帧抓到 3 排 ✗。
      规则是「每屏最多两排」，所以这里按字号逐档缩小重试，直到排数达标；
      全部档位都不行才截断（并返回截断标记，不静默丢内容）。
    返回 (fs, 折好行的文本, 是否被截断)"""
    for _scale in (1.0, 0.92, 0.85, 0.78, 0.72, 0.66):
        _fs = max(20, int(base_fs * _scale))
        _per = max(8, int(W * 0.88 / _fs))
        _lines = wrap_subs(text, _per).split("\\N")
        if len(_lines) <= max_lines:
            return _fs, "\\N".join(_lines), False
    return _fs, "\\N".join(_lines[:max_lines]), True


FADE = 0.30          # 章节间交叉淡化时长（秒）；与字幕游标扣减必须一致


_XFADE_OK = None
_BAR_OK = None


def _has_dynamic_drawbox(total=1.0):
    """★[2026-12-05] 底部进度条用 drawbox 的时间表达式 w='iw*t/DUR' 实现。
    ffmpeg 9 对这类表达式**直接判死**（Position, size or thickness out of range →
    整条滤镜链 Error reinitializing filters → 成片 0 字节），老版本则是静默忽略。
    实测：家庭电脑升级到 ffmpeg 9.1 后，原本能出片的兜底链立刻全挂。
    只能实跑一次探测（版本号判断不可靠），失败就跳过进度条，其余画面完全不变。"""
    global _BAR_OK
    if _BAR_OK is None:
        try:
            r = subprocess.run(
                # ★必须让滤镜跑多帧：ffmpeg 9 对时间表达式是在**滤镜重初始化**时才报错，
                #   早年我用 -frames:v 1 探测 ⇒ 只出 1 帧、根本不重初始化 ⇒ 误判为「支持」，
                #   结果真渲染（几百秒）立刻炸。这里给 1 秒 5fps = 5 帧，才跟真实场景一致。
                [FFMPEG, "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1:r=5",
                 "-vf", f"drawbox=x=0:y=ih-10:w='min(iw,iw*t/{total:.3f})':h=10:color=0x00E5FF@0.85:t=fill",
                 "-frames:v", "5", "-f", "null", "-"],
                capture_output=True, text=True, timeout=90)
            _BAR_OK = r.returncode == 0 and "out of range" not in (r.stderr or "")
        except Exception:                                  # noqa: BLE001
            _BAR_OK = False
    return _BAR_OK


def _has_xfade():
    """★[2026-12-05] xfade 是 ffmpeg ≥4.3 的滤镜。兜底机（家庭电脑）自带 2018 年版 4.0，
    没有 xfade ⇒ 原来整条合成在这一步静默失败（merged.mp4 不存在 → 烧字幕报错 → 白跑）。
    这里探测一次并缓存，缺了就退回 concat 硬切（画质相同、只是没有 0.3s 淡化）。"""
    global _XFADE_OK
    if _XFADE_OK is None:
        try:
            out = subprocess.run([FFMPEG, "-hide_banner", "-filters"],
                                 capture_output=True, text=True, timeout=60).stdout
            _XFADE_OK = " xfade " in out
        except Exception:                                  # noqa: BLE001
            _XFADE_OK = False
    return _XFADE_OK


def concat_xfade(parts, out, durs, fade=0.30):
    """★2026-11-10 新增：用 xfade 交叉淡化拼接分片，替代 concat demuxer 的硬切。

    为什么不用 concat -c copy：那条路是无损拼接，但段落之间是**硬切**。
    136 秒里硬切 6 次，观感就是「PPT 翻页」。xfade 做 0.3 秒交叉淡化，
    视觉上段落是「化」过去的，这是视频和幻灯片最直观的区别之一。

    ★关键：xfade 会让每一处转场把总时长**缩短 fade 秒**（两段重叠），
      所以调用方必须同步调整字幕时间轴，否则会重演「字幕落后」那个 bug。

    durs: 每段（未重叠时的）时长列表，用于算 offset。
    offset 是累计的：第 i 处转场的 offset = 前 i 段总时长 - i*fade。
    """
    n = len(parts)
    if n < 2:
        run([FFMPEG, "-y", "-i", parts[0], "-c", "copy", out], 600)
        return sum(durs[:1])

    # ★★[2026-12-07 血证] xfade 是 O(n²)：n 个分片串成 n 级链，ffmpeg 必须把所有分片
    #   同时解码进内存、逐级合成。141 个分片在 Modal(A100) 上跑了 2112 秒，
    #   被 1800 秒超时门限杀掉，产物 None。
    #   ★根因不是内存——搬云已经解决了内存；根因是**链式滤镜本身的算法复杂度**。
    #    之前在本地 194 分片把 NAS 逼重启，当时结论"搬到云端"只治了内存这个症状，
    #    分片数这个病根没动，所以换个机器照样炸，只是炸法从 OOM 变成超时。
    #   修法：分片一多就换算法——逐片首尾做短淡化，再 concat 硬拼。
    #     代价：转场从「0.3s 交叉化过去」变成「0.15s 快速淡」，观感差异很小；
    #     收益：35 分钟超时 → 2 分钟内完成。
    #   ★阈值 60 的来由：6~30 片的 2 分钟级视频走 xfade 一直正常（实测多年），
    #     过百片必炸。60 是中间的安全位。
    #   ★关键：这条路不走 xfade，所以**每片时长不变**，总时长 = sum(durs)，
    #     调用方算字幕轴时不需要减 fade 重叠——返回值已按这个口径给。
    # ★★[2026-12-07 用户反馈·重构] 「图片亮暗切换有点太生硬」
    #   ★血证：这条 >60 分支原来直接退化成「逐片首尾淡化 + concat 硬拼」，
    #     **完全没有转场**，81 片连刷 81 次「淡出→淡入」，用户看到的「一亮一暗地闪」
    #     就是这条路径造成的，不是 xfade 本身的问题。
    #   ★根因仍是 xfade 链式滤镜 O(n²)（141 片在 Modal 上 2112s 超时）。
    #   ★正解不是放弃 xfade，而是**缩短每条滤镜链**：
    #     把 n 片切成 m 组（每组 ≤ GROUP 片），组内做 xfade（多样转场），
    #     组间再用 xfade 拼（同样多样转场）。复杂度 O(m·GROUP²) 而非 O(n²)：
    #     81 片分 4 组 → 4×21² = 1764，对比单链 81² = 6561，快 3.7 倍，转场一种不少。
    #   ★时长口径：xfade 每处重叠 fade 秒，总时长 = sum - fade×(转场处数)，
    #     与单链口径一致，调用方算字幕轴不必区分走哪条分支。
    MAX_XFADE_PARTS = 60
    if n > MAX_XFADE_PARTS and _has_xfade():
        # ── 转场池（与单链分支同一套语义分池）──
        _PW = ["wipeleft", "wiperight", "slideleft", "slideright", "hlslice", "hrslice"]
        _PD = ["dissolve", "smoothleft", "smoothright", "hblur", "distance"]
        _PC = ["circleopen", "circleclose", "radial", "rectcrop"]
        _PS = ["pixelize", "fadegrays", "vuslice", "vdslice", "squeezeh", "squeezev"]
        _pl = [_PD, _PW, _PC, _PS]

        def _tr(idx, last):
            pool = _pl[idx % len(_pl)]
            for k in range(len(pool)):
                c = pool[(idx // len(_pl) + k) % len(pool)]
                if c != last:
                    return c
            return pool[0]

        GROUP = max(8, min(24, int((n ** 0.5) * 2.6)))
        groups = [list(range(i, min(i + GROUP, n))) for i in range(0, n, GROUP)]
        tmpdir = os.path.dirname(out) or "."
        gfiles, gdurs = [], []
        _used = []

        for gi, idxs in enumerate(groups):
            if len(idxs) == 1:
                gfiles.append(parts[idxs[0]])
                gdurs.append(float(durs[idxs[0]]))
                continue
            gf = os.path.join(tmpdir, f"_grp{gi:02d}.mp4")
            gcmd = [FFMPEG, "-y"]
            for j in idxs:
                gcmd += ["-i", parts[j]]
            gfc, pv, pa, ac, last = [], "0:v", "0:a", 0.0, ""
            for k in range(1, len(idxs)):
                ac += float(durs[idxs[k - 1]]) - fade
                t = _tr(gi * GROUP + k - 1, last)
                last = t
                _used.append(t)
                gfc.append(f"[{pv}][{k}:v]xfade=transition={t}:duration={fade}:offset={ac:.3f}[v{k}]")
                gfc.append(f"[{pa}][{k}:a]acrossfade=d={fade}[a{k}]")
                pv, pa = f"v{k}", f"a{k}"
            gfc.append(f"[{pv}]null[vo]")
            gfc.append(f"[{pa}]anull[ao]")
            gcmd += ["-filter_complex", ";".join(gfc), "-map", "[vo]", "-map", "[ao]",
                     *_venc("veryfast", 20),
                     "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                     "-pix_fmt", "yuv420p", gf]
            run(gcmd, 1800, retries=1)
            if not os.path.exists(gf):
                print(f"  ⚠️ 第 {gi+1} 组合成失败 ⇒ 退化为逐片淡化兜底")
                gfiles, gdurs = [], []
                break
            gfiles.append(gf)
            gdurs.append(sum(float(durs[j]) for j in idxs) - fade * (len(idxs) - 1))

        if len(gfiles) >= 2:
            # 组间再拼一层（组数少，单链 xfade 安全）
            fcmd = [FFMPEG, "-y"]
            for gf in gfiles:
                fcmd += ["-i", gf]
            ffc, pv, pa, ac, last = [], "0:v", "0:a", 0.0, ""
            for k in range(1, len(gfiles)):
                ac += gdurs[k - 1] - fade
                t = _tr(k + 7, last)
                last = t
                _used.append(t)
                ffc.append(f"[{pv}][{k}:v]xfade=transition={t}:duration={fade}:offset={ac:.3f}[v{k}]")
                ffc.append(f"[{pa}][{k}:a]acrossfade=d={fade}[a{k}]")
                pv, pa = f"v{k}", f"a{k}"
            ffc.append(f"[{pv}]null[vo]")
            ffc.append(f"[{pa}]anull[ao]")
            fcmd += ["-filter_complex", ";".join(ffc), "-map", "[vo]", "-map", "[ao]",
                     *_venc("veryfast", 20),
                     "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                     "-pix_fmt", "yuv420p", out]
            run(fcmd, 1800, retries=1)
            if os.path.exists(out):
                from collections import Counter as _C
                _mx = ", ".join(f"{k}×{v}" for k, v in _C(_used).most_common(8))
                print(f"  ✓ {n} 片 → {len(gfiles)} 组（每组≤{GROUP}）分组 xfade｜"
                      f"转场 {len(set(_used))} 种：{_mx}｜总长 {sum(gdurs) - fade*(len(gfiles)-1):.1f}s")
                return sum(gdurs) - fade * (len(gfiles) - 1)

        # ── 分组失败才退回逐片淡化 ──
        print(f"  ⚠️ 分组 xfade 未成 ⇒ 退回逐片淡化 + concat")
        faded = []
        for i, (pth, d) in enumerate(zip(parts, durs)):
            fp = os.path.join(tmpdir, f"_fd{i:03d}.mp4")
            fd = max(0.05, min(fade, float(d) / 4.0)) if d else 0.15
            vf = (f"fade=t=in:st=0:d={fd:.3f},"
                  f"fade=t=out:st={max(0.0, float(d) - fd):.3f}:d={fd:.3f}")
            af = (f"afade=t=in:st=0:d={fd:.3f},"
                  f"afade=t=out:st={max(0.0, float(d) - fd):.3f}:d={fd:.3f}")
            run([FFMPEG, "-y", "-i", pth, "-vf", vf, "-af", af,
                 *_venc("veryfast", 20),
                 "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                 "-pix_fmt", "yuv420p", fp], 300)
            if os.path.exists(fp):
                faded.append(fp)
        if len(faded) != n:
            print(f"  ⚠️ 逐片淡化只成功 {len(faded)}/{n} ⇒ 退回纯 concat 硬拼（成片仍完整）")
            faded = list(parts)
        lst = out + ".parts.txt"
        with open(lst, "w", encoding="utf-8") as f:
            for pth in faded:
                f.write("file '" + str(pth).replace("\\", "/") + "'\n")
        run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", lst,
             "-c", "copy", out], 1800, retries=1)
        print(f"  ✓ {n} 片 ⇒ 逐片短淡化 + concat（时长不缩短，字幕轴无需调整）")
        return sum(durs) if os.path.exists(out) else 0.0

    if n > MAX_XFADE_PARTS:
        tmpdir = os.path.dirname(out) or "."
        faded = []
        for i, (pth, d) in enumerate(zip(parts, durs)):
            fp = os.path.join(tmpdir, f"_fd{i:03d}.mp4")
            fd = max(0.05, min(fade, float(d) / 4.0)) if d else 0.15
            vf = (f"fade=t=in:st=0:d={fd:.3f},"
                  f"fade=t=out:st={max(0.0, float(d) - fd):.3f}:d={fd:.3f}")
            af = (f"afade=t=in:st=0:d={fd:.3f},"
                  f"afade=t=out:st={max(0.0, float(d) - fd):.3f}:d={fd:.3f}")
            r1 = run([FFMPEG, "-y", "-i", pth, "-vf", vf, "-af", af,
                      *_venc("veryfast", 20),
                      "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                      "-pix_fmt", "yuv420p", fp], 300)
            if os.path.exists(fp):
                faded.append(fp)
        if len(faded) != n:
            print(f"  ⚠️ 逐片淡化只成功 {len(faded)}/{n} ⇒ 退回纯 concat 硬拼（成片仍完整）")
            faded = list(parts)
        lst = out + ".parts.txt"
        with open(lst, "w", encoding="utf-8") as f:
            for pth in faded:
                f.write("file '" + str(pth).replace("\\", "/") + "'\n")
        run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", lst,
             "-c", "copy", out], 1800, retries=1)
        print(f"  ✓ {n} 片 > {MAX_XFADE_PARTS} ⇒ 逐片短淡化 + concat（时长不缩短，字幕轴无需调整）")
        return sum(durs) if os.path.exists(out) else 0.0

    if not _has_xfade():
        lst = out + ".parts.txt"
        with open(lst, "w", encoding="utf-8") as f:
            for pth in parts:
                f.write("file '" + str(pth).replace("\\", "/") + "'\n")
        run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out], 1800, retries=1)
        print("  ⚠️ 本机 ffmpeg 无 xfade（<4.3）⇒ 退回硬切拼接（转场无淡化，成片仍完整）")
        return sum(durs) if os.path.exists(out) else 0.0

    cmd = [FFMPEG, "-y"]
    for pth in parts:
        cmd += ["-i", pth]

    # ★★[2026-12-07 用户反馈] 「图片亮暗切换有点太生硬，可以参考剪映上的多种切换方式」
    #   原来全片写死 transition=fade —— 纯交叉淡化，80 处连刷同一种，
    #   观感就是「一亮一暗地闪」，用户原话「太生硬」。
    #   现在：按段落语义挑转场池 + 相邻绝不重复（同一种技法连续出现才显得廉价）。
    #     横向推（wipe/slide）→ 数据对比、平台横评，像翻数据表
    #     溶解（dissolve/smooth）→ 概念解释、机制说明，思维流
    #     圈开（circleopen/radial）→ 事实出处、事件陈述，干脆利落
    #     特殊（pixelize/hblur/fadegrays）→ 转折、预测，节奏变化
    #   全部是 ffmpeg 原生 xfade 转场，不额外占素材、不增加成本。
    _POOL_WIPE = ["wipeleft", "wiperight", "slideleft", "slideright", "hlslice", "hrslice"]
    _POOL_DISS = ["dissolve", "smoothleft", "smoothright", "hblur", "distance"]
    _POOL_CIRC = ["circleopen", "circleclose", "radial", "rectcrop"]
    _POOL_SPEC = ["pixelize", "fadegrays", "vuslice", "vdslice", "squeezeh", "squeezev"]
    _pools = [_POOL_DISS, _POOL_WIPE, _POOL_CIRC, _POOL_SPEC]
    _last_tr = ""
    _tr_used = []

    def _pick_tr(idx):
        """按序号轮换池 + 池内轮换，保证相邻不同。idx 从 0 开始。"""
        nonlocal _last_tr
        pool = _pools[idx % len(_pools)]
        for k in range(len(pool)):
            cand = pool[(idx // len(_pools) + k) % len(pool)]
            if cand != _last_tr:
                _last_tr = cand
                return cand
        _last_tr = pool[0]
        return pool[0]

    fc = []
    prev_v, prev_a = "0:v", "0:a"
    acc = 0.0
    for i in range(1, n):
        acc += durs[i - 1] - fade          # 累计到这一处转场的起点
        _trn = _pick_tr(i - 1)
        _tr_used.append(_trn)
        fc.append(
            f"[{prev_v}][{i}:v]xfade=transition={_trn}:duration={fade}:"
            f"offset={acc:.3f}[v{i}]"
        )
        fc.append(f"[{prev_a}][{i}:a]acrossfade=d={fade}[a{i}]")
        prev_v, prev_a = f"v{i}", f"a{i}"
    fc.append(f"[{prev_v}]null[vout]")
    fc.append(f"[{prev_a}]anull[aout]")
    if _tr_used:
        from collections import Counter as _C
        _mix = ", ".join(f"{k}×{v}" for k, v in _C(_tr_used).most_common())
        print(f"    转场混用 {len(set(_tr_used))} 种：{_mix}")
    cmd += ["-filter_complex", ";".join(fc),
            "-map", "[vout]", "-map", "[aout]",
            *_venc("veryfast", 20),
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-pix_fmt", "yuv420p", out]
    r = run(cmd, 1800)
    total = sum(durs) - fade * (n - 1)
    return total if os.path.exists(out) else 0.0


def load_word_timings(words_dir="/opt/data/assets/tts_words"):
    """★2026-11-10 新增：加载逐词时间戳表（由 tts_words.py 生成）。

    为什么单独建表而不是在管线里现取：
        管线对同一句是「复用缓存」的，不会重新请求 TTS，也就拿不到 WordBoundary 事件。
        所以由 tts_words.py 离线跑一遍，按 (文本|音色|语速|音调) 的 md5 存好，
        管线按句子文本反查 —— 零额外请求，且对缓存完全无侵入。

    返回: {句子文本: [{"o":偏移秒, "d":时长秒, "t":词}, ...]}
    """
    import glob
    import json as _json

    def _nz(z):
        """只保留中文/字母/数字。句子里的标点在 TTS 返回的词边界里是不出现的，
        不按这个规则归一，「一年下来，这台机器…」永远匹配不上「一年下来这台机器…」。"""
        return "".join(c for c in z if c.isalnum())

    out = {}
    if not os.path.isdir(words_dir):
        return out
    for jf in glob.glob(os.path.join(words_dir, "*.words.json")):
        try:
            with open(jf, encoding="utf-8") as f:
                words = _json.load(f)
            if not words:
                continue
            # 用首词偏移 + 各词文本把整句复原出来（去空格后比对，避开标点差异）
            joined = "".join(w["t"] for w in words)
            if joined:
                out[_nz(joined)] = words
        except Exception:
            continue
    return out


def karaoke_text(text, words, highlight=True, total=None):
    r"""把句子渲染成 ASS 卡拉OK：\k 标签让每个词依次变色。

    \k 的单位是 1/100 秒，且是**相对**的（libass 自己累加），所以每词一个即可。
    highlight=True 时把数字/专有名词额外染成青/品红，配合卡拉OK有层次。
    """
    if not words:
        return highlight_keywords(text) if highlight else text
    # ★2026-11-10：词边界的 duration 只覆盖「语音核心」，不含句首尾静音。
    #   实测一句 1.87s 的话，词时长加起来只有 0.95s —— 直接照搬会让字幕在
    #   0.95s 就把所有词走完、剩下 0.92s 僵在那里不动。按句子实际时长等比拉伸。
    raw = sum(max(0.01, w.get("d", 0.2)) for w in words)
    k = (total / raw) if (total and raw > 0.05 and total > raw) else 1.0
    parts = []
    for w in words:
        cs = max(1, int(round(w.get("d", 0.2) * k * 100)))
        t = w.get("t", "")
        if not t:
            continue
        parts.append(f"{{\\k{cs}}}{t}")
    body = "".join(parts)
    return body if body else (highlight_keywords(text) if highlight else text)


def highlight_keywords(text):
    """★2026-11-10 新增：字幕关键词高亮（动态字幕的第一步）。

    为什么不做逐字卡拉OK（\\k 标签）：那需要每个字的精确发音时长，而 edge-tts 的
    语速在句内不均匀（数字、英文词前后会自动拉长），用均分时间做的卡拉OK会错拍，
    看起来比不高亮更廉价。

    改做「关键词变色」——数字和专有名词变青/品红，其余保持白色。
    ASS 颜色是 &HBBGGRR&（注意是 BGR 不是 RGB）：
        青色   RGB(0,255,255)  → &HFFFF00&
        品红   RGB(255,0,255)  → &HFF00FF&
        恢复白 RGB(255,255,255)→ &HFFFFFF&
    """
    CYAN = r"{\c&HFFFF00&}"
    MAGENTA = r"{\c&HFF00FF&}"
    WHITE = r"{\c&HFFFFFF&}"

    # 专有名词优先（避免被数字规则切碎），按长度降序保证「Hermes Agent」先于「Hermes」
    PROPER = ["Hermes Agent", "Hermes", "Anthropic", "DeepSeek", "OpenAI",
              "B站", "QQ", "微信", "飞书", "cookie", "header", "API"]
    out = text
    # 占位符用 Unicode 私有区字符（U+E000+）—— 原来的写法 \x00{下标}\x00 里面带数字，
    # 会被下面的数字正则二次匹配，把「Hermes Agent」拆成「Hermes \fbox{0} gent」。
    marks = []

    def _ph():
        return chr(0xE000 + len(marks))

    for w in sorted(PROPER, key=len, reverse=True):
        if w in out:
            p = _ph()
            out = out.replace(w, p, 1)
            marks.append((p, MAGENTA + w + WHITE))

    # 数字（511 / 1511 / 12 这类，是这类视频的核心证据）
    def _num(m):
        p = _ph()
        marks.append((p, CYAN + m.group(0) + WHITE))
        return p

    out = re.sub(r"\d[\d,\.]*", _num, out)
    for p, rep in marks:
        out = out.replace(p, rep)
    return out


def filter_dup_subs(segs, card_titles, min_len=6):
    """把「和卡片大标题一字不差」的字幕置空（返回新列表）。

    ★[2026-12-05 新增，用户对标研究的第 ③ 条改造]
      现象：成片里左栏大字「腾讯公开失败轨迹」，底部字幕同时滚「腾讯公开失败轨迹」，
            同一句话占两个展示位，观感像卡碟。
      根因：chunk 模式卡片 spec 从 assets 取，assets 的 title 就是稿件章节名，
            而该章节第一句 TTS 也正好是章节名 ⇒ 必然同字。
      取舍：**置空而不是删条目** —— 时间轴必须保持完整（删条目会让后续字幕整体前移，
            与语音错位）。置空后 write_ass 跳过不渲染。
      min_len：太短的句子（如「影响是，」）即使相同也不处理，避免字幕出现长时间空白。
    """
    norm = {re.sub(r"[\s，。！？、,.!?]", "", str(t)) for t in card_titles if t}
    out = []
    for s in segs:
        text = str(s[3]) if len(s) > 3 else ""
        key = re.sub(r"[\s，。！？、,.!?]", "", text)
        if key and len(key) >= min_len and key in norm:
            out.append((s[0], s[1], s[2], ""))
        else:
            out.append(tuple(s))
    return out


def write_ass(subs, ass_path, W, H, words_map=None):
    fs = max(28, int(H * 0.062))        # 1080p→66 / 720p→44 / 1920 竖→118(过大, 取上限)
    fs = min(fs, int(H * 0.075), int(W * 0.075))
    mv = int(H * 0.055)
    # ★[2026-10-15] 竖版：① 抖音/快手/视频号的**底部约 15%** 被平台 UI（昵称/文案/进度条）压住，
    #   字幕贴底会与 UI 叠字 ⇒ MarginV 提到 0.13H（字幕落在 0.78~0.87H 的可视区）。
    #   ② 1080 宽的竖屏按 0.075W=81px 的字号，一行只放得下 ~11 字 ⇒ 实测 46 段里 **31 段**被
    #   截断（fit_subs 缩到 0.66 档仍超两排）。改为按**本片最长的一条**反推字号上限：
    #   保证「最长那条两排放得下」，宁可字小一点也不丢内容。
    if H > W:
        mv = int(H * 0.15)
        _maxlen = max((len(str(t)) for _, _, t in subs), default=0)
        if _maxlen:
            fs = max(26, min(fs, int(W * 0.88 * 2 / (_maxlen * 1.08))))
    per = max(8, int(W * 0.88 / fs))    # 手工折行：libass 对 CJK 长句不保证自动折行
    _trunc = 0
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
# ★[2026-12-17] 字幕加底色条：BorderStyle 1→3（libass：BT=3 用 OutlineColour 画不透明底框，
#   Outline 即框的留白），否则字幕直接压在真实网页截图上、白底页面上几乎读不清。Shadow 1→0 免重影。
Style: Default,{ASS_FONTNAME},{fs},&H00FFFFFF,&H000000FF,&H00101010,&H00101010,-1,0,0,0,100,100,0,0,3,10,0,2,{int(W*0.06)},{int(W*0.06)},{mv},134

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(header)
        for s, e, text in subs:
            # ★[2026-12-05 修「字幕与卡片标题重复」] 空串直接跳过。
            #   上游 filter_dup_subs 会把「与卡片大标题一字不差」的字幕 text 置空
            #   （体验上：卡片已经把那句话放大显示，底部再滚一遍等于浪费一个展示位、
            #    而且 look 像卡碟）。置空而不是删条目，是为了保留时间轴不被破坏。
            if not str(text).strip():
                continue
            # [2026-09-22 FIX] 半角逗号只把「非数字内部」的转全角。
            #   旧版无脑 replace(",", "，") 会把 90,558 变成 90，558（数字里出现中文逗号）。
            safe = text.replace("\n", " ")
            safe = re.sub(r"(?<!\d),(?!\d)", "，", safe)
            # ★ 自适应：字号逐档缩小直到 ≤2 排；缩过字号时用内联 \\fs 覆盖
            _fs, safe, _cut = fit_subs(safe, W, H, fs, max_lines=2)
            if _cut:
                _trunc += 1
            _ov = f"{{\\fs{_fs}}}" if _fs != fs else ""
            # ★高亮放在 fit_subs 之后：折行/字号已经算完，{\c} 标签不会干扰字数统计
            # ★2026-11-10 卡拉OK：有逐词时间戳就用 \k 标签，否则退回关键词高亮
            # 查表键必须与 load_word_timings 的 _nz 一致（只留中文/字母/数字）
            _key = "".join(c2 for c2 in text if c2.isalnum())
            _words = (words_map or {}).get(_key)
            if _words:
                _body = karaoke_text(text, _words, total=float(e) - float(s))
            else:
                _body = highlight_keywords(safe)
            f.write(f"Dialogue: 0,{ts(s)},{ts(e)},Default,,0,0,0,,{_ov}{_body}\n")
    if _trunc:
        print(f"  ⚠️ 字幕自适应：{_trunc} 条被截断（内容过长，已缩字号仍超两排）")
    return len(subs)


def append_progress_bar(ass_path, W, H, dur):
    """往已写好的 ass 追加「随播放长出来」的底部进度条（labss 绘图 + \t 动画）。

    ★[2026-12-05 根因] 原来的 drawbox 方案是**假的**：drawbox 表达式里的 `t` 是
      **线宽(thickness)**，不是时间 —— w='iw*t/DUR' 恒等于 iw*(10/DUR)，得到的是
      一条静态满格线，任何版本都不会动；ffmpeg 9.1 还因为算出的值越界直接
      "Position, size or thickness out of range" 把整条滤镜链判死（成片 0 字节）。
      libass 的 \t 动画是标准特性，4.x~9.x 行为一致，也不再依赖 ffmpeg 版本探测。"""
    if not dur or dur <= 0.2 or W < 64 or H < 32:
        return
    bar_h = max(6, int(round(H * 0.009)))          # 1080p → 10px
    ms = int(dur * 1000)
    try:
        with open(ass_path, "r", encoding="utf-8") as f:
            content = f.read()
        style = ("Style: Progress,%s,%d,&H00FFE500,&H00FFE500,&H00FFE500,&H00FFE500,"
                 "0,0,0,0,100,100,0,0,1,0,0,1,0,0,0,1\n"
                 % (ASS_FONTNAME, max(8, int(H * 0.02))))
        if "[Events]" not in content:
            return
        # ★[2026-12-24 实测] 末条字幕的换行丢失 ⇒ 「…资源」和 "Dialogue: 5,…Progress" 粘在一行，
        #   抽帧可见底部字幕条里滚出 ASS 源码（观众看到 Dialogue: 5,0:00:00.00…）。这里归一化后再追加。
        content = re.sub(r"(?<!\n)(Dialogue: 5,)", r"\n\1", content)
        if content and not content.endswith("\n"):
            content += "\n"
        content = content.replace("[Events]", style + "\n[Events]", 1)
        ev = ("Dialogue: 5,0:00:00.00,%s,Progress,,0,0,0,,"
              "{\\an1\\pos(0,%d)\\p1\\fscx1\\t(0,%d,\\fscx100)}"
              "m 0 0 l %d 0 %d %d 0 %d{\\p0}\n"
              % (ts(dur), H, ms, W, W, -bar_h, -bar_h))
        # ★[2026-12-24] 对标 B 站竞品 BV1DRUQzTEGM（193s / 35 次换屏 / 5.5s 一屏）：
        #   它右上角常驻「日期 · 截至时间」时间戳（如「2026.12.23 · 截至 22:43」），观众一眼知道信息新鲜度。
        #   用法：MV3_STAMP="2026-12-24 · 数据截至 22:43"
        _stamp = (os.environ.get("MV3_STAMP") or "").strip()
        if _stamp:
            ev += ("Dialogue: 5,0:00:00.00,%s,Progress,,0,0,0,,"
                   "{\\an9\\pos(%d,%d)\\fs%d\\c&H00FFFF&\\bord0\\shad0}%s\n"
                   % (ts(dur), W - 40, int(H * 0.035), max(16, int(H * 0.024)), _stamp))
        with open(ass_path, "w", encoding="utf-8") as f:
            f.write(content + ev)
    except Exception as e:                          # noqa: BLE001
        print(f"  ⚠️ 进度条跳过（{type(e).__name__}: {e}）")


# ---------------------------------------------------------------- 主流程

def _psi_io():
    """当前磁盘 IO 压力（PSI some avg60），用于把"超时"归因到盘而不是脚本"""
    try:
        for line in open("/proc/pressure/io"):
            if line.startswith("some"):
                return float(line.split("avg60=")[1].split()[0])
    except Exception:
        pass
    return -1.0


def run(cmd, timeout=600, retries=0, cwd=None):
    """跑 ffmpeg。

    ★[2026-10-16 根因修复] 本机随机 IOPS≈170；PSI(io) 80%+ 时，连 `-c copy`（纯流复制、
    正常 <1s）的步骤也会撞 120s 超时 ⇒ make_video 直接判「❌ 视频生成失败」⇒ **无 MP4 成片**
    ⇒ 抖音/视频号/快手/Twitter 四个平台连坐「无成片」跳过（2026-10-16 晚版实测）。
    处理：① 超时不再一票否决，按 retries 重试；② 每次超时打印当时 PSI 便于归因；
         ③ 只对"本该极快"的 `-c copy` 步骤开 retries，重编码步骤保持 0（避免拖爆外层 3300s 预算）。
    """
    last = None
    for i in range(retries + 1):
        try:
            return subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired as e:
            last = e
            print(f"⏱ ffmpeg 超时 {timeout}s（第 {i+1}/{retries+1} 次）"
                  f" psi_io_some_avg60={_psi_io():.0f}% cmd={' '.join(str(c) for c in cmd[:6])}…", flush=True)
        except Exception as e:
            last = e
            print(f"⚠️ ffmpeg 异常 {type(e).__name__}: {str(e)[:120]}", flush=True)
    raise last


def make_video(md, out, W, H, slides_path, slide_mode, max_chars, voice, rate, pitch,
               subs_on, brand, keep_tmp=False, assets=None, hook="auto", motion=False,
               bgm=None, bgm_gain="-22dB", hook_cards=None, twist=True):
    if not os.path.exists(FONT):
        print(f"❌ 缺中文字体（候选：{', '.join(p for p, _ in FONT_CANDIDATES)}）")
        return False
    print(f"🔤 字体: {FONT} → ASS:{ASS_FONTNAME}")
    slides = load_slides(slides_path)
    aspec = {}
    if assets:
        with open(assets, encoding="utf-8") as f:
            aspec = json.load(f)
    sections = parse_script(md)
    if not sections:
        print("❌ 口播稿没解析出内容")
        return False
    print(f"📝 章节: {len(sections)} 段 | 尺寸 {W}x{H} | 分镜 {slide_mode} | 字幕 {'on' if subs_on else 'off'}")

    # ★前 3 秒钩子（2026-10-13）：开场首帧固定三种钩子之一
    hook_sentence, hook_kind, hook_matched = opening_hook(sections)
    if hook != "auto":
        hook_kind, hook_matched = hook, True
    hook_badge = HOOK_BADGE.get(hook_kind, hook_kind)
    # ★[2026-12-05] 封面式钩子卡：--hook-card "clash:4 张卡|38 个模型?|说明" / "ask:…？|副文" / "num:16000 美元|单卡 12 年涨 40 倍"
    #   按顺序替换前 N 张卡（N≤3），第 1 张＝封面，第 2 张≈3s 反问，第 3 张≈5s 数字。
    _hook_cards = []
    _raw_cards = list(hook_cards or []) or hook_cards_from_md(md)
    if _raw_cards and not hook_cards:
        print(f"🎣 钩子卡来自稿件 HOOKCARD 注释：{len(_raw_cards)} 张")
    for _spec in _raw_cards:
        _kd, _, _rest = _spec.partition(":")
        _kd = (_kd or "clash").strip().lower()
        if _kd not in HOOK_CARD_KINDS:
            print(f"⚠️ 未知钩子卡类型 {_kd}（可选 clash/ask/num），本条忽略")
            continue
        _parts = [x.strip() for x in _rest.split("|") if x.strip()]
        if _parts:
            _hook_cards.append({"kind": _kd, "parts": _parts})
    if _hook_cards:
        print(f"🎬 封面式钩子卡 {len(_hook_cards)} 张：" +
              " → ".join(f"{c['kind']}({'/'.join(c['parts'])[:18]})" for c in _hook_cards))
    print(f"🎣 前3秒钩子: 【{hook_kind}】{hook_sentence}"
          f"{'' if hook_matched else '  ⚠️ 首句无强钩子信号 → meta 标 needs_rewrite'}")

    # ★[2026-10-27] 中间产物目录允许覆盖：Windows 上 /opt/data/... 不存在，
    #   会导致 ass 文件写到奇怪的地方、subtitle 读取失败（实测 ffmpeg: ass_read_file fopen failed）。
    tmpdir = os.environ.get("MV3_TMPDIR", "").strip() or "/opt/data/gzh_drafts/tmp_video_v3"
    os.makedirs(tmpdir, exist_ok=True)
    # ★2026-11-19 修「渲染临时目录无限膨胀」：每次渲染留 chunk_*.mp4 / merged*.mp4，
    #   历史实测累积 8635 个文件，渲染峰值 5.9GB ⇒ 撑爆 page cache，宿主可用内存掉到 557MB。
    #   开跑前先清 2 小时前的残留（防上次异常中断遗留），成功后整目录清空（见收尾处）。
    try:
        import time as _t2
        _cut = _t2.time() - 7200
        _n = 0
        for _f in os.listdir(tmpdir):
            _p = os.path.join(tmpdir, _f)
            try:
                if os.path.isfile(_p) and os.path.getmtime(_p) < _cut:
                    os.remove(_p)
                    _n += 1
            except Exception:
                pass
        if _n:
            print(f"  🧹 预清理临时目录：删除 {_n} 个 2 小时前的残留文件")
    except Exception:
        pass

    # 1) TTS
    segs = []      # (mp3, start, end, text, section, chunk_idx)
    t = 0.0
    total = 0
    for sec, lines in sections:
        for chunk in build_chunks(lines, max_chars):
            for piece in split_for_tts(chunk, max_chars):
                total += 1
    # ★[2026-10-08 优化] 先**并发预热**所有待合成段，再走原循环（原循环会命中缓存 ⇒ 秒级）
    #   实测依据: 该环节原为串行，53 段约 5-10 分钟，是 30 分钟视频生成的最大头。
    _pending = []
    for sec, lines in sections:
        for chunk in build_chunks(lines, max_chars):
            for piece in split_for_tts(chunk, max_chars):
                if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", clean_text(piece)):
                    continue
                _mp3 = os.path.join(tmpdir, _tts_cache_key(clean_text(piece), voice, rate, pitch))
                if os.path.exists(_mp3) and os.path.getsize(_mp3) > MIN_MP3_BYTES and audio_dur(_mp3) >= MIN_MP3_DUR:
                    continue                      # 缓存命中，不必预热
                _pending.append((clean_text(piece), _mp3))
    if _pending:
        print(f"  ⚡ 并发预热 TTS: {len(_pending)} 段（并发 6）…")
        _t0 = time.time()
        tts_prebatch([t for t, _ in _pending], voice, rate, pitch, conc=6, tmpdir=tmpdir)
        print(f"  ⚡ 并发预热完成: {time.time() - _t0:.1f}s（串行原需约 {len(_pending) * 7}s）")
    done = 0
    skipped = 0
    for sec, lines in sections:
        for chunk in build_chunks(lines, max_chars):
            for piece in split_for_tts(chunk, max_chars):
                done += 1
                # 缓存改为「内容寻址」：同一段文字永远同一文件。旧的 c{序号:05d}.mp3 在
                # 有段失败时其后序号整体前移，复用会把 A 段音频配到 B 段文本上（2026-09-23 修复）
                mp3 = os.path.join(tmpdir, _tts_cache_key(clean_text(piece), voice, rate, pitch))
                if os.path.exists(mp3) and os.path.getsize(mp3) > MIN_MP3_BYTES:
                    _d0 = audio_dur(mp3)
                    if _d0 >= MIN_MP3_DUR:
                        segs.append((mp3, t, t + _d0, piece, sec))
                        t += _d0
                        print(f"  [{done}/{total}] ⏩ 复用缓存 {_d0:4.1f}s  {piece[:32]}")
                        continue
                if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", clean_text(piece)):
                    print(f"  ⏭ 段{done} 纯标记/无语音内容（跳过，不计缺失）")
                    skipped += 1
                    continue
                ok = tts(piece, mp3, voice, rate, pitch)
                for extra in range(4):          # edge-tts 抽风时必须补跑，绝不静默丢段
                    if ok:
                        break
                    time.sleep(3.0 + extra * 2)
                    ok = tts(piece, mp3, voice, rate, pitch)
                if not ok:
                    print(f"  ❌ 段{done} 合成失败(补跑4轮仍失败): {piece[:30]}")
                    continue
                d = audio_dur(mp3)
                segs.append((mp3, t, t + d, piece, sec))
                t += d
                print(f"  [{done}/{total}] {d:4.1f}s  {piece[:36]}")
                time.sleep(0.35)
    if not segs:
        print("❌ 无音频产出")
        return False
    dur = t
    print(f"🎵 总时长 {dur:.1f}s ({dur/60:.1f}分) / {len(segs)} 段")
    if len(segs) + skipped < total:
        print(f"⚠️ 缺 {total - len(segs) - skipped} 段音频 → 成片缺内容，必须重跑（勿直接发布）")

    # ★时长一致性硬校验（2026-11-04）：成片时长必须和口播稿字数对得上。
    #   实测事故：4370 字应 874 秒，成片只有 248 秒（丢 72%），但流程照常合成并声称成功。
    _han = len(re.findall(r"[\u4e00-\u9fff]", "\n".join(s[3] for s in segs)))
    _expect = _han / 5.0 / max(1.0, (1.0 + float(str(rate).rstrip("%")) / 100.0 if "%" in str(rate) else 1.0))
    if _expect > 30 and dur < _expect * 0.85:
        print(f"❌ 时长校验失败：实测 {dur:.1f}s，按 {_han} 字应约 {_expect:.0f}s（缺 {100*(1-dur/_expect):.0f}%）")
        print(f"   → 拒绝合成残缺视频。请检查 TTS 失败段 / 缓存残片（MIN_MP3_BYTES={MIN_MP3_BYTES}）")
        return False

    perf("① TTS+加载完成")
    # 2) 分镜 → 幻灯片
    slides_list = []   # (png, start, end, label)
    if slide_mode == "chapter":
        # ★★★[2026-12-18 根因修复] 原写法 `grp = [s for s in segs if s[4] == sec]` 按**章节名**取组成员。
        #   周评稿里同名章节会重复多次（实测 friday：'主线在价格形态上…' 7 次、'把三层验真…' 7 次、
        #   '结尾' 3 次）⇒ 每一个同名幻灯片都圈走全部同名段 ⇒ 时间轴按重复次数翻倍：
        #   TTS 实测 640.9s → 成片 1435s（2.24×），字幕跟着标到 1435s。
        #   修法：按 seg 的出现顺序把「连续同名的段」切成一个章节组，同名章节各自独立成组。
        _grp_seq, _cur = [], []
        for s in segs:
            if _cur and s[4] != _cur[-1][4]:
                _grp_seq.append(_cur)
                _cur = []
            _cur.append(s)
        if _cur:
            _grp_seq.append(_cur)
        print(f"  🗂 章节分组：{len(_grp_seq)} 组（按段顺序切，不按章节名）")
        for grp in _grp_seq:
            sec = grp[0][4]
            if not grp:
                continue
            title, sub, foot = slides.get(sec, (None, "", ""))
            if not title:
                if sec == "开场" and hook_sentence:
                    # ★前 3 秒只放钩子句：不铺背景、不带副标题
                    title, sub = hook_sentence, ""
                else:
                    head = grp[0][3]
                    title = _clip(head, 26)
                    sub = _clip(grp[1][3], 22) if len(grp) > 1 else ""
            # ★[2026-12-08] 第 7 个元素 = 原句文本。关键词配图必须用**原句**去匹配：
            #   title/sub 是 LLM 改写过的卡片摘要（为了让长句好看），改写后assets 关键词
            #   大量失配 ⇒ 实测 100 个镜头里 44 个没配上图，纯文字卡占 43.5%。
            slides_list.append((sec, title, sub, foot, grp[0][1], grp[-1][2],
                                (grp[0][3] if grp and len(grp[0]) > 3 else "")))
    else:
        n = len(segs)
        # ★[2026-11-12] 卡片文字一次 LLM 批量摘要（18 句一次请求）；
        #   失败/超时自动退回 card_key() 规则版，再不行用「章节 序号」。
        _llm_cards = card_key_batch([s[3] for s in segs])
        if _llm_cards:
            print(f"  🏷  卡片摘要：LLM 生成 {len(_llm_cards)}/{n} 条")
        else:
            print(f"  🏷  卡片摘要：LLM 不可用，退回规则提取")
        # ★★★[2026-12-08 用户反馈根因修复] 「图片太多、切换过快、每张信息太少」
        #   旧逻辑是**一句一帧**：81 句 → 100 帧 → 平均 2.17s/帧，而用户最初的要求
        #   是 40-50 张图、每张 3.6-4.5s。为追求「素材参与度 100%」把帧数堆上去，
        #   结果观众连截图标题都没读完就切走了。
        #   改法：按**累计时长**聚合，一帧至少 MV3_MIN_FRAME_SEC（默认 3.8s），
        #   2-3 句合成一帧 ⇒ 60 帧左右、每帧 3.6-4.3s，回到用户要的节奏。
        _minf = float(os.environ.get("MV3_MIN_FRAME_SEC", "3.8"))
        _groups = []          # [(start, end, [texts], section)]
        for s in segs:
            # ★ 判据用「加进来这一句之后本帧总长」是否超上限，而不是只看跨度。
            #   实测单句 ≈3.2s，旧写法 _minf*1.45=5.5 时 25 句只合并了 3 次（→22 帧），
            #   等于没合并。上限取 _minf*1.35≈5.1s ⇒ 平均 2 句/帧，帧数砍半。
            # ★ 实测单句 ≈3.2s，两句 6.4s。上限必须 >6.4s 才能真正两两成组，
            #   否则「合并」形同虚设（v12b 实测 25 句→23 帧，只并了 2 次）。
            #   取 _minf*1.75≈6.65s ⇒ 典型 2 句/帧。
            if _groups and ((s[2] - _groups[-1][0]) <= _minf * 1.75):
                _g = _groups[-1]
                _g[1] = s[2]
                _g[2].append(s[3])
            else:
                _groups.append([s[1], s[2], [s[3]], s[4]])
        if _groups and len(_groups) > 1 and (_groups[-1][1] - _groups[-2][1]) < _minf * 0.55:
            _last = _groups.pop()                 # 末尾太短的一片并进前一片，避免闪一帧
            _groups[-1][1] = _last[1]
            _groups[-1][2].extend(_last[2])

        # ★★★[2026-12-08 用户「有的和文本讲述的话题没有关联」的根因修复]
        #   「这就有点意思了」「所以问题来了」这类**纯过渡句**本身没有任何主题词，
        #   关键词匹配必然落空 ⇒ 只能从兜底池随机取一张 ⇒ 观众看到「一句感叹配一张
        #   无关的图表」。实测 75s 处：字幕「这就有点意思了」配「Lean 类型检查耗时对比」。
        #   修法：过渡句不单独成帧，强制并进**前一帧**（順着上个话题的图继续说），
        #   这样既不会出现无关联配图，每帧停留也自然变长。
        _TRANS = ("这就有点意思", "所以问题来了", "问题就在", "但事情没", "结果呢",
                  "那么问题", "这就完了", "也就是说", "换句话说", "于是问题",
                  "好，", "所以呢", "然后呢", "接下来", "说到这儿", "你看")
        _merged_trans = 0
        if len(_groups) > 1:
            _keep = [_groups[0]]
            for _g in _groups[1:]:
                _txt = "".join(_g[2])
                # 判据：句子里含过渡词 **且** 去掉过渡词后几乎没有实义（<=14 字）
                _is_trans = (len(_txt) <= 20 and any(t in _txt for t in _TRANS))
                if _is_trans:
                    _keep[-1][1] = _g[1]              # 时间延到本句结束
                    _keep[-1][2].extend(_g[2])
                    _merged_trans += 1
                else:
                    _keep.append(_g)
            _groups = _keep
        if _merged_trans:
            print(f"  🔗 过渡句并入前帧：{_merged_trans} 句 ⇒ 变为 {len(_groups)} 帧")
        print(f"  🎞  分镜合并：{len(segs)} 句 → {len(_groups)} 帧"
              f"（每帧≥{_minf}s，平均 {(segs[-1][2]-segs[0][1])/max(1,len(_groups)):.1f}s）")
        segs_for_slides = _groups
        for i, s in enumerate(segs_for_slides):
            _txt = s[2][0] if s[2] else ""
            _key = _llm_cards.get(_txt) or card_key(_txt) or f"{s[3]} {i+1}/{len(segs_for_slides)}"
            # ★[2026-12-08] 第 7 个元素 = 原句 s[3]。chunk 模式（实际在用的模式）之前
            #   只存了 LLM 改写后的 _key，关键词配图拿改写文本去匹配原始关键词 ⇒
            #   实测 100 个镜头 44 个配不上图、纯文字卡占 43.5%、14 张素材从未被用。
            #   chapter 分支早先已修，这里才是真正生效的那条路。
            # 一帧对应一组句子：时间取组首.start~组尾.end，原句取组内最长的那句
            # （最长句承载关键词最多，配图命中率最高，也最贴合这一帧的主题）
            _best_txt = max(s[2], key=len) if s[2] else ""
            slides_list.append((f"{s[3]} {i+1}/{len(segs_for_slides)}", _key, "", "",
                                s[0], s[1], _best_txt))
    pngs = []
    _vid_used: dict = {}      # ★[2026-12-05] 记录哪些 spec 的动画已经播过（chunk 续段用末帧）
    _twists = 0
    # ★2026-12-06 运镜记录必须在这里初始化：函数内 locals() 是快照，
    #   写在循环里取 locals 只会留下最后一条（实测 34 段只打印出 1 条）。
    _motion_log = []
    _hook_consumed = 0     # 钩子卡吃掉的句子数（chunk 一卡一句 ⇒ 后面这些下标要跳过）

    # ★[2026-12-08] 素材兜底轮转：关键词匹配不到时，不要留空白成「纯文字卡」。
    #   实测 v7：100 帧里 14 帧无图（纯文字卡 11.7%），而同一批 assets 里还有 8 张素材
    #   从未被用过（其中 7 张是真实截图）。等于「有图不用，却让画面开天窗」。
    #   兜底策略：按 (真实截图 > 数据图表 > AI概念图, 使用次数少) 排序取一张。
    #   ★ 只用已有素材，不重做、不新增 —— 增量修复，避免返工。
    _asset_use = {}          # 素材路径 -> 已使用次数
    _cat_dur = {}            # 类别 -> 已占用时长（兜底按配额补缺口用）
    _pool_cat = {}           # 素材路径 -> 类别（避免每次都从路径重算）
    _sha_cat = {}            # 素材 sha -> 类别（GHA 上路径被压平，靠 sha 兜底）
    _cat_rank = {"真实截图": 0, "数据图表": 1, "AI概念图": 2}
    _fallback_pool = []
    _seen_pool = set()          # ★ 必须按 img 去重：assets 是「关键词→素材」映射，
    #   同一条素材被多个关键词引用（实测 50 张图对应 121 个关键词条目），
    #   不去重会让兜底反复取到同一张，复用次数反而更高。
    for _k, _v in (aspec or {}).items():
        if not isinstance(_v, dict) or not _v.get("img"):
            continue
        _p = str(_v["img"])
        if _p in _seen_pool or not os.path.exists(_p):
            continue
        _seen_pool.add(_p)
        # ★★★[2026-12-08] 类别必须看 **img 路径**，不能看 src。
        #   src 是画在画面上的「来源说明」（arxiv.org / Princeton IAS），
        #   早先为修「画面泄漏文件路径」把 src 从路径改成了标签 ⇒ 靠 src 判类别时
        #   55 张图全变成「其他」：兜底配额失效、同类均衡跨类乱换
        #   （实测把 lean 代码仓库截图换成成本图表）。img 路径里的
        #   shots_/charts_/aiimg_ 特征词一直都在，用它判断才稳。
        _src = str(_p)
        _c = ("真实截图" if "shots_" in _src else
              "数据图表" if ("charts_" in _src) else
              "AI概念图" if ("aiimg_" in _src or os.path.basename(_src).startswith("shot")) else
              "其他")
        _pool_cat[_p] = _c
        _fallback_pool.append((_c, _p, _v))
    _fallback_pool.sort(key=lambda t: (_cat_rank.get(t[0], 9), os.path.basename(t[1])))
    if os.environ.get("MV3_DEBUG_MATCH"):
        print(f"  [pool] 兜底素材池 {len(_fallback_pool)} 张"
              f"（截图 {sum(1 for t in _fallback_pool if t[0]=='真实截图')} 张）", flush=True)
    for i, _sl in enumerate(slides_list):
        # ★★★[2026-12-08] 每轮必须显式重置。原来靠 REC.add 里 locals().get("_used_img")
        #   兜底，一旦某帧走了不带赋值的分支（视频段 continue / 分支改写），就会
        #   串到上一帧的值或 None ⇒ 实测 manifest 15 帧全记成「纯文字卡」，
        #   而日志明明打印了「🖼 N/M 图文帧 <- xxx.png」。日志对、manifest 错，
        #   等于闸门数据全废。显式重置 + 直接传变量，不猜。
        _used_img = None
        _blen = 0            # ★[2026-12-24] kw 命中词长（给「同类均衡」让路的判据）
        label, title, sub, foot, st, en = _sl[:6]
        _raw_line = _sl[6] if len(_sl) > 6 else ""     # 原句，仅供关键词匹配
        png = os.path.join(tmpdir, f"slide{i:03d}.png")
        # ★[2026-12-05] 封面式钩子卡：只切**开场**那几张卡，绝不占用后面的章节卡。
        #   第一版实现踩过的坑：直接 i<N 替换前 N 张，而 chapter 模式下 slides_list 就是
        #   「一章一张」→ 3 张钩子卡把「第一部分/第二部分」的内容卡全部吃掉，
        #   成片变成 3 张静态大字卡 + 27 秒音频，等于没有内容。
        #   正确做法：把开场的**句子时间轴**切成 3 段，每段一张钩子卡（自然得到 3-5s），
        #   开场剩余句子仍走常规卡。
        if slide_mode == "chunk" and i < _hook_consumed:
            # 这句子已经被前一张钩子卡占用，跳过常规渲染（否则同一时间段出两张卡）
            continue
        if i == 0 and _hook_cards:
            # ★[2026-12-07 修正] chunk 模式一卡一句 ⇒ 按「当前卡时间范围」筛 segs 只得到
            #   1 句，第 2/3 张钩子卡被 break 掉。实测 v4 成片：第 1 秒是钩子卡（8/10），
            #   第 5 秒退化成普通文字卡（6/10，版式跟封面重复）。
            #   钩子卡切的是「开场前 N 句」⇒ 直接取 segs 头部 N 句，不按当前卡范围筛。
            _n_card = min(len(_hook_cards), len(segs))
            _open_segs = list(segs[:_n_card])
            _used = 0
            for _j, _hc in enumerate(_hook_cards[:_n_card]):
                if _j >= len(_open_segs):
                    break
                _hs, _he = _open_segs[_j][1], _open_segs[_j][2]
                _hp = os.path.join(tmpdir, f"hook{_j:02d}.png")
                render_hook_card(_hp, W, H, _hc["kind"], _hc["parts"], brand=brand,
                                 tag=(brand or ""), idx=_j)
                pngs.append((_hp, _hs, _he, False))
                print(f"  🎣 钩子卡{_j + 1}[{_hc['kind']}] {_hs:.1f}-{_he:.1f}s "
                      f"({_he - _hs:.1f}s) {_hc['parts'][0][:20]}")
                _used = _j + 1
            _hook_consumed = _used    # 后面的句子卡跳过，避免与钩子卡时间重叠
            if _used and _used < len(_open_segs):
                _rs, _re_ = _open_segs[_used][1], en
                render_slide(png, W, H, label, title, sub, foot, brand, seed=i,
                             progress=None, badge=None)
                pngs.append((png, _rs, _re_, False))
                print(f"  🖼  开场剩余 {_rs:.1f}-{_re_:.1f}s → 常规卡")
            elif _used:
                pass
            else:
                render_slide(png, W, H, label, title, sub, foot, brand, seed=i, badge=hook_badge)
                pngs.append((png, st, en, False))
            continue
        # 第三级回退 = 取「第 i 个章节名」；sections 可能是 dict（取键）也可能是 list[tuple]（取首元素）。
        # 原写法 list(sections)[i] 在 list[tuple] 形态下把元组当字典键 ⇒ TypeError: unhashable type: 'list'
        # （2026-09-23 修复：本机 7 章节、未传 --assets 时必崩，TTS 白跑 9 分钟）
        fb = ""
        if i < len(sections):
            s_i = sections[i]
            fb = str((s_i[0] if isinstance(s_i, (list, tuple)) else s_i) or "")
        _spec_sec = aspec.get(label) or aspec.get(str(label).split()[0]) or aspec.get(fb)
        # ★[2026-12-24 修根因] kw 命中优先于「章节键」：早报素材清单带章节键（第一部分…），
        #   而下面是 `if not spec` 才查 kw ⇒ kw 永远不生效 ⇒ 一章十几句共用一张图，
        #   用户实测「介绍的字幕文稿和显示的图像搭配不起来」。改为 kw 先命中、章节键兜底。
        spec = None
        if aspec:
            # ★[2026-12-08] 原句优先：assets 的关键词是从真实资讯文本抽的，
            #   LLM 改写后的 title（如「450万行 一张卡」）常常不含原始关键词（如「450万行Lean代码」）。
            _hit = " ".join([str(_raw_line or ""), str(title or ""), str(sub or "")])
            _best, _blen = None, 0
            for _k, _v in aspec.items():
                if not str(_k).startswith("kw:"):
                    continue
                for _w in str(_k)[3:].split("|"):
                    _w = _w.strip()
                    if _w and _w in _hit and len(_w) > _blen:
                        _best, _blen = _v, len(_w)
            spec = _best
            if spec is None:
                spec = _spec_sec
            if not spec and _fallback_pool:
                # ★[2026-12-08] 兜底不能只按「用得最少」轮转。实测 v8：纯文字卡确实压到 0%，
                #   但真实截图只有 19.1%（门槛 45%）—— 因为轮转是均匀的，而三类素材存量
                #   本来就不均（截图 25 / 图表 16 / AI 18），均匀轮转必然补不齐配额。
                #   改为「先补缺口最大的类别」：算已用时长占比 vs 目标配额，差的先上。
                _quota = {"真实截图": 0.45, "数据图表": 0.30, "AI概念图": 0.25}
                _tot = sum(_cat_dur.values()) or 1.0
                def _gap(_t):
                    _c = _t[0]
                    _want = _quota.get(_c, 0.0)
                    _have = _cat_dur.get(_c, 0.0) / _tot
                    # 缺口越大排越前；同类内再按使用次数少、文件名顺
                    return (-round(_want - _have, 3), _asset_use.get(_t[1], 0),
                            os.path.basename(_t[1]))
                _fallback_pool.sort(key=_gap)
                _c0, _p0, _v0 = _fallback_pool[0]
                spec = dict(_v0)
                if os.environ.get("MV3_DEBUG_MATCH"):
                    print(f"  [fallback] i={i} 关键词未命中 → 兜底用 {os.path.basename(_p0)}（{_c0}）",
                          flush=True)
            if os.environ.get("MV3_DEBUG_MATCH"):
                print(f"  [match] i={i} hit=「{_hit[:46]}」"
                      f" -> {(os.path.basename(str(_best.get('img','-'))) if _best else '无')}"
                      f" 词长={_blen}", flush=True)
        _is_video = False
        if spec and spec.get("img"):
            # ★[2026-12-08] 命中图之后再做一次「同类均衡」。
            #   原因：手工给某句话指定某张图，必然导致热门图被反复挂（实测 h100_spec 挂了
            #   10 个关键词、c16_four_asks 被 6 个镜头连用 16.2s，观众一眼看出在凑数）。
            #   但「这句话配哪张图」在同类里其实是可替换的 —— 讲显存的句子配 H100 规格页
            #   或 TPU 规格页都成立。所以：保持类别语义不变，只在同类里选用得最少的那张。
            #   效果：复用次数自然摊到 ≈ 命中帧数 / 该类张数，不用手工调 142 条。
            _cur_cat = _pool_cat.get(str(spec["img"]), "")
            # ★[2026-12-24 修根因] 「同类均衡」会把关键词精确命中的图换成同类里用得最少的那张
            #   ⇒ 早报实测：字幕「百度文心智能体平台停运」配成量子位「百度百舸具身」、
            #   「私有云 17.5 亿」配成 IT之家 QClaw。用户反馈「字幕和图像搭配不起来」的根因。
            #   判据：kw 命中词长 ≥8（=整句/原始标题级命中）时不做均衡，保持精确配图。
            if _cur_cat and os.environ.get("MV3_BALANCE", "1") != "0" and _blen < 8:
                _same = [_t for _t in _fallback_pool if _t[0] == _cur_cat]
                if len(_same) > 1:
                    _best_t = min(_same, key=lambda _t: (_asset_use.get(_t[1], 0),
                                                         os.path.basename(_t[1])))
                    if _asset_use.get(_best_t[1], 0) < _asset_use.get(str(spec["img"]), 0):
                        if os.environ.get("MV3_DEBUG_MATCH"):
                            print(f"  [balance] i={i} {os.path.basename(str(spec.get('img')))}"
                                  f"→{os.path.basename(_best_t[1])}（同类均衡）", flush=True)
                        spec = dict(spec)
                        spec["img"] = _best_t[1]
            _asset_use[str(spec["img"])] = _asset_use.get(str(spec["img"]), 0) + 1
            _pc = _pool_cat.get(str(spec["img"]), "")
            if _pc:
                _cat_dur[_pc] = _cat_dur.get(_pc, 0.0) + max(0.1, (en - st))
        if spec:
            import news_slide
            s = dict(spec)
        else:
            # ★[2026-12-13 修] 无素材（--assets 未传 / 池为空）时 spec 为假值，
            #   原代码只在 if 体里绑定 s ⇒ 下一行 s.get("src") 直接
            #   UnboundLocalError: cannot access local variable 's'
            #   ⇒ 整条本地渲染在 TTS 成功（16 段/88s）之后崩在画面阶段，白跑一遍配音。
            #   这里兜底成空 dict：无素材照样能出「背景+文字」帧，不再崩。
            s = {}
        # ★[2026-12-08] src 是画在画面上的「来源说明」，绝不能是本地文件路径。
        #   数据层已修（assets 的 src 改成 arxiv.org 之类），这里再兜一道：
        #   一旦上游漏修，宁可这一帧不显示来源，也不能让观众看到
        #   /opt/data/content_out/shots_450w_v2/xxx.png 这种东西。
        _s0 = str(s.get("src") or "")
        if _s0.startswith("/") or _s0.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) or "/opt/data" in _s0:
            s.pop("src", None)
        # ↓↓↓ ★★★[2026-12-08 缩进修复] 以下代码必须与上面的 if **同级**。
        #   上一版插 s.pop("src") 时把整段「视频段处理 + 渲染图文帧」误缩进进了 if 体内
        #   ⇒ src 已改成 arxiv.org 这类标签后条件永远不成立 ⇒ render() 一次都没执行
        #   ⇒ manifest 15 帧全记「纯文字卡」、成片全是背景加文字。
        #   症状极具欺骗性：匹配日志正常、背景张数正常、不报任何错。
        if spec:
            # ★[2026-12-13 修] 这里原本写的是 `if True:`（12-08 修缩进时插的硬编码），
            #   后果有两个，都致命：
            #     ① 下面 3075 行的 `else:`（纯文字卡分支）永远走不到 ⇒ 无素材必崩；
            #     ② 无素材时仍进入图文分支调用 news_slide.render，而 news_slide 只在
            #        `if spec:` 里 import 过 ⇒ UnboundLocalError: news_slide。
            #   改回 `if spec:` 后：有素材走图文帧、无素材走 render_slide 纯文字卡，
            #   两条路都通，且 render() 不会因为 src 判断被误缩进而失效。
            # ★2026-11-10：支持视频段（数字滚动动画 / 网页录屏）。
            #   有 video 字段就直接用该视频当背景，不再渲染静态 png。
            _vid = s.get("video")
            if _vid and os.path.isfile(str(_vid)):
                # ★[2026-12-05 修「数字倒退」真根因]
                #   chunk 模式下 label 形如「第一部分 3/56」，aspec.get(label.split()[0])
                #   ⇒ **同一章的每个 chunk 都命中同一个 spec**，也就都用同一个 video。
                #   动画只有 30s，而一章常被切成 5~8 个 chunk，每段都从 0 重播
                #   ⇒ 实测 22s=349亿、25s=322亿，观众看到数字来回跳。
                #   修法：把整章动画按 chunk 的**时间轴连续切片** —— 第 1 段播动画
                #   [0,t1]、第 2 段播 [t1,t2]…这样数字只会一路滚到底，既不重播也不静止。
                _vkey = id(spec)
                _off = float(_vid_used.get(_vkey, 0.0))
                _seg = max(0.5, float(en) - float(st))
                _vclip = f"{_vid}.off{_off:07.2f}.mp4"
                if not os.path.exists(_vclip):
                    run([FFMPEG, "-y", "-ss", f"{_off:.2f}", "-i", str(_vid),
                         "-t", f"{_seg + 0.6:.2f}", "-an",
                         *_venc("veryfast", 20),
                         "-pix_fmt", "yuv420p", _vclip], 240)
                if os.path.exists(_vclip) and os.path.getsize(_vclip) > 8000:
                    _vid_used[_vkey] = _off + _seg
                    png = _vclip
                    _is_video = True
                    print(f"  🎬 {i + 1}/{len(slides_list)} 动画片[{_off:.1f}s+{_seg:.1f}s] "
                          f"<- {os.path.basename(str(_vid))}")
                    pngs.append((png, st, en, True))
                    continue
                # 切片失败才退回末帧静态图
                _last = str(_vid) + ".last.png"
                if not os.path.exists(_last):
                    run([FFMPEG, "-y", "-sseof", "-0.15", "-i", str(_vid),
                         "-frames:v", "1", "-update", "1", _last], 120)
                if os.path.exists(_last) and os.path.getsize(_last) > 5000:
                    _vid_used[_vkey] = _off + _seg
                    pngs.append((_last, st, en, False))
                    print(f"  🖼 {i + 1}/{len(slides_list)} 动画末帧(切片失败) <- "
                          f"{os.path.basename(_last)}")
                    continue
            s.setdefault("title", title)
            s.setdefault("sub", sub)
            _used_img = s.get("img")          # manifest：本帧真实使用的素材
            # ★[2026-12-24 用户反馈「左侧灰色区域太大」] layout=full ⇒ 满屏信息图卡：
            #   不再走 news_slide.render（左图右文 + 深色底，会留大片灰底），直接把
            #   16:9 的卡整幅铺满（卡里自带标题/章节胶囊/来源/页码）。字幕与进度条仍由 ASS 叠。
            if str(s.get("layout")) == "full" and _used_img and os.path.exists(str(_used_img)):
                try:
                    _im = Image.open(str(_used_img)).convert("RGB").resize((W, H), Image.LANCZOS)
                    _im.save(png)
                    print(f"  🖼 {i + 1}/{len(slides_list)} 满屏信息图(full) <- {os.path.basename(str(_used_img))}")
                except Exception as _e:                              # noqa: BLE001
                    print(f"  ⚠️ full 贴图失败（{type(_e).__name__}），回退 news_slide")
                    news_slide.render(png, W, H, s, brand)
            else:
                news_slide.render(png, W, H, s, brand)
            if i == 0 and hook_badge:          # ★前 3 秒钩子标签（assets 路径）
                _stamp_hook_badge(png, W, H, hook_badge)
            print(f"  🖼 {i + 1}/{len(slides_list)} 图文帧({s.get('layout') or 'auto'}) <- {os.path.basename(str(s.get('img') or '无图'))}")
        else:
            _used_img = None                  # 纯文字卡，本帧无素材
            render_slide(png, W, H, label, title, sub, foot, brand, seed=i,
                         progress=(i + 1) / len(slides_list) if slide_mode == "chunk" else None,
                         badge=(hook_badge if i == 0 else None))
        # ★[2026-12-05] 每条（每章）最后一张打「反转」角标：短剧节奏要求每 60-90s 给一个小高潮，
        #   内容上的反转由稿件末句承担，这里负责让观众**看见**"下面这句才是真结论"。
        # ★[2026-12-05 修正] 不能再写 i >= len(_hook_cards)：钩子卡现在切的是**开场的时间轴**，
        #   不占用 slides_list 的索引，于是 chapter 模式下 i 最大只到 2，「i>=3」永远不成立 ⇒
        #   反转角标一处都没打上（实测 _twists=0）。判据改成「跳过开场即可」。
        if not _is_video and twist and i > 0:
            _nxt = slides_list[i + 1][0] if i + 1 < len(slides_list) else None
            _sec_cur = (label or "").split(" ")[0]
            _sec_nxt = (_nxt or "").split(" ")[0]
            if _nxt is None or _sec_nxt != _sec_cur:
                try:
                    _stamp_hook_badge(png, W, H, "反转 · 结论在最后")
                    _twists += 1
                except Exception:                                # noqa: BLE001
                    pass
        pngs.append((png, st, en, _is_video))
        # manifest：img 记的是**实际要打开的文件**，Recorder 会校验存在性+sha1，
        # 路径失效/参数被丢弃时 img_ok=false，闸门立刻红。
        _seg_s = locals().get("s")
        REC.add(i, png, st, en, img=_used_img, is_video=_is_video,
                layout=(_seg_s.get("layout") if isinstance(_seg_s, dict) else None))
    if _twists:
        print(f"🔁 段尾反转角标 {_twists} 处")
    print(f"🖼  背景 {len(pngs)} 张")
    perf(f"② 幻灯片渲染完成({len(pngs)}张)")

    # 3) 分片合成（每张幻灯片 + 其时间段音频）
    parts = []
    # ★2026-11-10：字幕时间轴修正游标。**必须放在循环外**——放循环内会每章重置，
    #   导致每章都从 0 开始计时、时间互相覆盖（实测只重建 9/51 句，末句退到 97.30s）。
    _cursor = 0.0
    _fix_time = {}
    # ★2026-11-10：收集每个分片真实时长（xfade 算 offset 要用）。
    #   不要事后用 ffprobe 反查 —— 容器里 FFPROBE 常量未定义，实测全部返回 0，
    #   症状是「原合计 0.00s」且所有转场堆在第 0 秒。
    # ★★[2026-12-07 用户反馈·血证] 「连续两镜头用相同的图片，就直接不用闪一下」
    #   根因：每个句子一个分片，同一张图被连续两句复用时（81 句 / 41 张图，复用必然发生），
    #   xfade 会在两句之间做一次交叉淡化 —— 观众看到的是「同一张画面莫名其妙闪一下」，
    #   这是最伤质感的瑕疵，比转场单调更致命。
    #   修法：相邻且同图（且都不是视频段）的分片合并成一个 part —— 画面不切，
    #   但字幕 segs 仍然逐句走（grp 按 st/en 区间收集，合并后自动含两句）。
    #   副作用：该段停留变长，但原本就是同一画面，观感是「镜头稳住了」，不是卡住。
    if len(pngs) > 1:
        _mp, _nmg = [], 0
        for _it in pngs:
            if (_mp and not _it[3] and not _mp[-1][3]
                    and str(_it[0]) == str(_mp[-1][0])):
                _pv = _mp[-1]
                _mp[-1] = (_pv[0], _pv[1], _it[2], False)
                _nmg += 1
            else:
                _mp.append(_it)
        if _nmg:
            print(f"  ✓ 同图相邻合并 {_nmg} 处：{len(pngs)} → {len(_mp)} 片（同画面不再闪）")
        pngs = _mp

    _part_durs = []
    for i, (png, st, en, _is_vid) in enumerate(pngs):
        grp = [s for s in segs if s[1] >= st - 1e-6 and s[2] <= en + 1e-6]
        if not grp:
            continue
        clist = os.path.join(tmpdir, f"cat{i}.txt")
        # ★2026-11-10 用户「配音要优化」：句间插 180ms 静音。
        #   实测 edge-tts 忽略换行/空行（A/B 版时长完全相同 6.48s），停顿只能在音频层做。
        #   效果：4 句从 7.46s → 8.16s，听感明显更像人说话而不是赶稿。
        # ★2026-11-10 用户「每个资讯之间需要时间停顿」：
        #   原来只有句间 180ms，章节（=每条资讯）之间完全无停顿，一条接一条像赶稿。
        #   改：句间 320ms（更像人说话）+ 章节间 700ms（换条资讯时留换气时间）。
        # ★[2026-12-05] 允许环境变量覆盖：Windows 兜底机（家庭/工作电脑）没有 /opt/data，
        #   写死路径会让 use_sil=False ⇒ 句间与章节间停顿全部消失，听感变成赶稿。
        SIL = os.environ.get('MV3_SIL_SENTENCE') or '/opt/data/assets/silence_320ms.mp3'      # 句间
        SIL_CHAPTER = os.environ.get('MV3_SIL_CHAPTER') or '/opt/data/assets/silence_700ms.mp3'  # 章节间
        use_sil = os.path.exists(SIL) and len(grp) > 1
        is_last_chapter = (i >= len(pngs) - 1)
        gap_after_chapter = 0.0
        # ★2026-11-10 修「字幕与语音不同步」：
        #   根因是 segs 的时间轴在 :1479-1533 构造时只累加**纯音频时长**，
        #   而分片合成时会额外插入静音（句间 320ms + 章节 700ms）并在段尾补 0.3s。
        #   实测 51 句累计偏差 19.61s（= 51 × 385ms），到片尾字幕已经落后近 20 秒。
        #   修法：在这里按分片真实节奏重建时间轴，循环结束后回写 segs。
        for _idx, _s in enumerate(grp):
            _d0 = _s[2] - _s[1]                     # 该句纯音频时长
            _fix_time[id(_s)] = (_cursor, _cursor + _d0)
            _cursor += _d0
            if use_sil and _idx < len(grp) - 1:
                _cursor += 0.32                     # 句间静音
        with open(clist, "w", encoding="utf-8") as f:
            for _idx, s in enumerate(grp):
                # Windows 路径必须转正斜杠：concat demuxer 把 \ 当转义符（兜底机踩过）
                f.write("file '" + str(s[0]).replace("\\", "/") + "'\n")
                if use_sil and _idx < len(grp) - 1:
                    f.write(f"file '{SIL}'\n")
            # 章节末尾停顿（最后一章不用，避免片尾拖尾）
            if os.path.exists(SIL_CHAPTER) and not is_last_chapter:
                f.write(f"file '{SIL_CHAPTER}'\n")
                gap_after_chapter = 0.70
        aud = os.path.join(tmpdir, f"a{i}.mp3")
        run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", clist, "-c", "copy", aud],
            300, retries=1)          # ★2026-10-16: 120→300 + 重试（-c copy 本应 <1s）
        part = os.path.join(tmpdir, f"p{i}.mp4")
        seg_dur = grp[-1][2] - grp[0][1]
        # ★ 加停顿后音频变长，-t 必须同步加上停顿，否则停顿会在末尾被截掉
        n_gap = max(0, len(grp) - 1)
        gap_total = (n_gap * 0.32 if use_sil else 0.0) + gap_after_chapter
        dur = seg_dur + gap_total + 0.3
        # 章节末：静音 700ms
        # ★xfade 会把这一段与下一段重叠 FADE 秒 ⇒ 字幕游标要同步扣掉，
        #   否则每过一次转场字幕就往后错 FADE 秒（6 段累计 1.8s）。最后一段不转场，不扣。
        # ★[2026-11-12 修「字幕比视频长 5.13s」] 这里原来还 `+ 0.3`（段尾缓冲）。
        #   但分片 ffmpeg 同时用了 -shortest 和 -t dur，音频只到 seg_dur+gap_total 就停，
        #   **实际输出不含这 0.3s** ⇒ 18 片游标累计多算 5.4s，片尾字幕跑到视频外看不见
        #   （实测 ASS 末句 133.81s vs 视频 128.68s）。所以游标不加，dur 仍留作 -t 上限。
        _cursor += gap_after_chapter
        if i < len(pngs) - 1:
            _cursor -= FADE
        if motion:
            # ★2026-12-06 L1 动态化：原来全片统一「中心推近 1.00→1.10」，看两分钟就腻，
            #   而且运镜方向与画面内容无关。现在按这句话的语义挑运镜：
            #   数据→拉远、条列→纵移、人物→推进、风景→横移，同语义内轮换避免相邻同款。
            # ★2026-11-09 修致命 bug：d={frames} 配 -loop 1 ⇒ zoompan 对每一帧输入都再展开
            #   frames 帧 ⇒ 成片只有一半时长。d=1 = 每输入帧只出 1 帧，靠 -loop 持续供帧。
            _grp_text = " ".join(str(x[3]) for x in grp if len(x) > 3) or ""
            _mk = pick_motion(_grp_text, i)
            _strength = 0.14 if (os.environ.get("MV3_MOTION") or "").lower() == "pro" else 0.10
            vf = _motion_filter(_mk, dur, W, H, fps=25, strength=_strength)
            _motion_log.append((i, _mk))
            # ★[2026-12-05 修「数字倒退」] 动画段（_is_vid）原来用 -stream_loop -1 无限循环。
            #   但 news_slide_anim 生成的动画只有 22s，章节音频常 25~35s ⇒ 视频循环播放
            #   ⇒ 数字从 349亿 滚回 0 再滚上来（实测 22s=349亿、25s=322亿，观众直接看到倒退）。
            #   正解：动画**只播一次**，播完用 tpad 克隆最后一帧冻住到音频结束。
            if _is_vid:
                _src = ["-i", png]
                vf += ",tpad=stop_mode=clone:stop_duration=9999"
            else:
                _src = ["-loop", "1", "-i", png]
            r = run([FFMPEG, "-y"] + _src + ["-i", aud,
                     "-filter_complex", vf,
                     *_venc("veryfast", 20),
                     "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                     "-pix_fmt", "yuv420p", "-shortest", "-t", f"{dur:.2f}", part], 900)
        else:
            # ★[2026-12-05] 同 motion 分支：动画段只播一次再冻结，避免数字循环倒退。
            if _is_vid:
                _src = ["-i", png]
                _vfarg = ["-vf", "tpad=stop_mode=clone:stop_duration=9999"]
            else:
                _src = ["-loop", "1", "-i", png]
                _vfarg = []
            # 视频段不能用 -tune stillimage（那是给纯静态图的优化），否则动态画面会被压糊
            _tune = [] if _is_vid else ["-tune", "stillimage"]
            r = run([FFMPEG, "-y"] + _src + ["-i", aud,
                     ] + _venc("veryfast", 20) + _tune + _vfarg + [
                     "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
                     "-pix_fmt", "yuv420p", "-shortest", "-t", f"{dur:.2f}", part], 300)
        if os.path.exists(part) and os.path.getsize(part) > 20000:
            parts.append(part)
            # ★[2026-11-12 修「第一章之后声音与卡片不同步」的根因]
            #   原来记的是理论上限 dur(= seg_dur + gap_total + 0.3)，但上面 ffmpeg 同时用了
            #   `-shortest` 和 `-t {dur}`：音频只有 seg_dur+gap_total 长，-shortest 会让输出
            #   停在音频结束 ⇒ **每片实际比记录的 dur 少 0.3s**。
            #   18 片累计多算 5.4s，_part_durs 拿去算 xfade offset 就整体偏后
            #   ⇒ 后段卡片/字幕越来越滞后（实测成片 128.67s vs 代码算 134.11s，差 5.44s）。
            #   修法：不信推算，直接读分片真实时长（18 次 ffprobe 约 1 秒，远比错位便宜）。
            _real = audio_dur(part)
            _part_durs.append(_real if _real > 0.5 else max(0.5, dur - 0.3))
        else:
            # ★[2026-12-07] run() 用 capture_output=True ⇒ ffmpeg 的 stderr 全被吞掉。
            #   实测 Windows 上 103 个分片全失败，控制台只有一句「❌ 无视频分片」，
            #   完全看不出原因（是滤镜不支持？路径非法？编码器缺失？）。
            #   失败时必须把 stderr 的尾巴打出来，否则跨机器渲染等于盲飞。
            _err = (getattr(r, "stderr", b"") or b"").decode("utf-8", "ignore").strip().splitlines()
            _tail = _err[-1][:180] if _err else "无 stderr"
            print(f"  ❌ 分片 {i + 1} 失败 rc={getattr(r, 'returncode', '?')} "
                  f"{os.path.basename(str(part))} | {_tail}")
    # ★2026-11-10：把分片真实时间轴回写到 segs（修「字幕与语音不同步」）
    _patched = 0
    for _k, _seg in enumerate(segs):
        if id(_seg) in _fix_time:
            _ns, _ne = _fix_time[id(_seg)]
            segs[_k] = (_seg[0], _ns, _ne) + tuple(_seg[3:])
            _patched += 1
    print(f"  ⏱ 字幕时间轴重建：{_patched}/{len(segs)} 句，"
          f"末句结束 {max((x[2] for x in segs), default=0):.2f}s")
    try:
        _ml = _motion_log
        if _ml:
            from collections import Counter
            _dist = Counter(k for _i, k in _ml)
            print(f"  🎬 运镜分布: {dict(_dist)}｜{' → '.join(k for _i, k in _ml[:8])}")
    except Exception:                                        # noqa: BLE001
        pass
    perf(f"③ 分片合成完成({len(parts)}段)")
    if not parts:
        print("❌ 无视频分片")
        return False

    plist = os.path.join(tmpdir, "parts.txt")
    with open(plist, "w", encoding="utf-8") as f:
        for p in parts:
            f.write("file '" + str(p).replace("\\", "/") + "'\n")
    merged = os.path.join(tmpdir, "merged.mp4")
    # ★2026-11-10：改用 xfade 交叉淡化拼接（原来 concat -c copy 是硬切，观感像 PPT 翻页）。
    #   FADE 必须与字幕时间轴的扣减保持一致，否则字幕会重新不同步。
    _all_durs = list(_part_durs)
    if len(parts) >= 2:
        _merged_dur = concat_xfade(parts, merged, _all_durs, FADE)
        print(f"  ✨ 转场 xfade：{len(parts)} 段 / 每处 {FADE}s / "
              f"合并后 {_merged_dur:.2f}s（原合计 {sum(_all_durs):.2f}s）")
    else:
        run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", plist, "-c", "copy", merged],
            600, retries=1)

    perf("④ concat 完成")
    # 4) 烧字幕
    # ★[2026-10-27] 必须绝对化：Windows 烧字幕时 run(cwd=tmpdir) 会切目录，
    #   相对路径 out.mp4 就会落到 tmp/ 里，外层判 exists(final_tmp) 直接假 ⇒ 白编一遍还报失败。
    out = os.path.abspath(out)
    final_tmp = out + ".tmp.mp4"
    if subs_on:
        ass = os.path.join(tmpdir, "subs.ass")
        _wmap = load_word_timings()
        print(f"  🎤 逐词时间戳: {len(_wmap)} 句可用")
        # ★[2026-11-12 归一化兜底] 别再猜「分片到底含不含那 0.3s 缓冲」了：
        #   实测两个方向都错过 —— 游标 +0.3 时字幕超视频 5.13s，去掉后又短 4.46s
        #   （段数从 18 变 22，误差随之变号，说明逐个推算本身不可靠）。
        #   最稳做法：直接读合并后视频的真实时长，把整条字幕轴线性缩放到与之等长。
        #   字幕是「跟读」性质，线性缩放不会破坏句内节奏，但能保证首尾严格对齐。
        _vdur = audio_dur(merged)
        _lt = max((s[2] for s in segs), default=0.0)
        if _lt > 1 and _vdur > 1 and abs(_lt - _vdur) > 0.4:
            _k = _vdur / _lt
            segs = [(s[0], s[1] * _k, s[2] * _k) + tuple(s[3:]) for s in segs]
            print(f"  📐 字幕时间轴归一化：{_lt:.2f}s → {_vdur:.2f}s (×{_k:.4f})")
        # ★[2026-12-05 第③条改造] 字幕与卡片大标题一字不差时置空（详见 filter_dup_subs）
        _card_titles = [str(_x[1]) for _x in slides_list if len(_x) > 1 and _x[1]]
        _n_before = sum(1 for _s in segs if str(_s[3]).strip())
        # ★[2026-12-24] 逐句分帧（MV3_MIN_FRAME_SEC=0.1）时，每帧卡片标题继承自章节素材，
        #   而「字幕去重」会把与卡片标题相同的句子置空 ⇒ 实测 49 句里 13 帧没有字幕条，
        #   观众以为「视频没字幕」。给一个开关：MV3_SUB_DEDUP=0 关掉去重（教程/白嫖类必开）。
        if os.environ.get("MV3_SUB_DEDUP", "1") != "0":
            segs = filter_dup_subs(segs, _card_titles)
        _n_after = sum(1 for _s in segs if str(_s[3]).strip())
        if _n_before > _n_after:
            print(f"  🔇 字幕去重：{_n_before - _n_after} 句与卡片标题重复，已隐藏")
        write_ass([(s[1], s[2], s[3]) for s in segs], ass, W, H, words_map=_wmap)
        # ★★★[2026-12-08 位置修正] 字幕审查必须在 write_ass **之后**。
        #   上一版插在了 ass 变量定义之后（3246），而 write_ass 在 3288 ——
        #   审查跑的时候文件还不存在，直接报「❌ ASS 不存在」，等于白检查。
        #   这是典型的「检查器本身失效但看起来像在跑」：日志有输出、无异常、结果无效。
        #   放在这里：ASS 已落盘 → 能查时间轴/字数/边距/字体，且仍早于烧录（零成本修复窗口）。
        if os.environ.get("MV3_AUDIT_SUBS", "1") != "0":
            try:
                sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
                import audit_subs
                # ★★★[2026-12-08] 先自动修叠字，再审查。
                #   语速提到 1.9 倍后句子变短、字幕窗口收窄，实测冒出 3-5 处真叠字
                #   （两条字幕在画面同一位置叠着显示，很难看）。
                #   修法：前一条结束时间提前到后一条开始前 0.05s；
                #   若前一条因此不足 0.5s（只闪一下），说明这两句本该是一条 ⇒ 文本合并。
                #   只在**真叠字**（>0.35s 过渡容差）时动手，正常过渡不碰。
                _fx, _mg = audit_subs.auto_fix_overlaps(ass, W, H)
                if _fx or _mg:
                    print(f"  🔧 字幕叠字自动修复：截短 {_fx} 处、合并 {_mg} 处")
                _argv_bak = sys.argv
                _fontdir = os.path.dirname(FONT) if FONT and os.path.exists(FONT) else "/opt/data/fonts"
                sys.argv = ["audit_subs", ass, "--size", f"{W}x{H}", "--font-dir", _fontdir]
                _rc = audit_subs.main()
                sys.argv = _argv_bak
                if _rc == 1 and os.environ.get("MV3_AUDIT_SUBS") == "strict":
                    print("❌ 字幕审查未过（strict）⇒ 中止，避免烧录出废片")
                    return False
            except Exception as _se:                            # noqa: BLE001
                print(f"  ⚠️ 字幕审查异常（不影响出片）：{str(_se)[:120]}")
        # 底部进度条（libass 动画，跨 ffmpeg 版本稳定），时长取合并后视频真实长度
        append_progress_bar(ass, W, H, _vdur)
        # ★2026-11-10：把 ass 复制到成片旁边。混音脚本（mix_bgm.py）要从它里面
        #   读出「哪些句含高亮关键词」来精确插音效，而 tmpdir 会在收尾时被清空。
        try:
            import shutil as _sh
            _sh.copy(ass, out + ".ass")
        except Exception:
            pass
        # ★[2026-10-10] libass 经 fontconfig 找字体；项目内字体（如 LXGW）不在扫描目录里
        #   ⇒ 字幕回退成豆腐块。显式 fontsdir 指到所用字体所在目录，自包含、不改系统。
        _fontdir = os.path.dirname(FONT)
        # ★[2026-10-27] Windows 上 filter 参数里的 `:` 是参数分隔符、`\` 是转义符，
        #   直接塞 D:\... 进去会被 ffmpeg 切成 ass=D + 一堆垃圾 ⇒ 整链 "❌ 合成失败"。
        #   必须转成 D\:/dir/file.ass 这种形式（Linux 侧保持原样）。
        if os.name == "nt":
            # ★[2026-10-27] 老版 ffmpeg(N-92722 2018) 的 ass 滤镜**不认** D\: 转义，
            #   会把 D\:/... 解析成「文件名=D\、original_size=/...」直接报错。
            #   解决：cwd 切到 ass / 字体所在目录，滤镜里只写裸文件名，全程没有冒号。
            _a = os.path.basename(ass)
            _ass_filter = f"ass={_a}"
            _run_cwd = tmpdir
        else:
            _a, _fd = ass, _fontdir
            _ass_filter = f"ass={_a}" + (f":fontsdir={_fd}" if os.path.isdir(_fontdir) else "")
            _run_cwd = None
        # ★2026-11-10 画质修复：这里是「分片已编码 → 再叠字幕重编码」的第二次压缩。
        #   原 crf 20 + veryfast 双重损失，实测成片码率仅 193kbps（B站 1080p 建议 2000-4000）。
        #   改 crf 18 + preset medium：文件稍大但画质明显更稳；静态卡仍是 stillimage 分支，不受影响。
        # ★2026-11-10 新增：底部进度条。
        #   ASS 无法动态改变图形宽度（它只有文字和绘图指令，没有随时间变化的表达式），
        #   所以只能靠 ffmpeg 的 drawbox 用时间表达式 w='iw*t/DUR' 实现。
        #   放在 y=ih-10（贴底 10px），高 10px，青色谱（与字幕高亮同色系）。
        #   时长取本片实际音频总长，保证进度条与内容严格同步、到片尾正好满格。
        _total = 0.0
        try:
            for _sg in segs:
                if float(_sg[2]) > _total:
                    _total = float(_sg[2])
        except Exception:
            _total = 0.0
        if _total <= 0:
            _total = 1.0
        # ★[2026-12-05 根因] 必须夹 min()：成片实际时长总比 _total 略长（合并 417.35 vs 音频 417.32），
        #   末尾那一帧算出 w = iw*417.35/417.32 = 1920.0006 > iw ⇒ ffmpeg 9.1 判
        #   "Position, size or thickness out of range" 并让整条滤镜链失败（成片 0 字节）。
        #   ffmpeg 5.x / 9.0.1 会容忍这种越界，所以以前只在 Windows 新版本上炸。
        # ★[2026-12-05] 进度条改由 append_progress_bar() 写进 ass 实现，不再用 drawbox
        #   （drawbox 的 t 是线宽不是时间，做不出动画；9.1 还会整链失败）。
        _vchain = _ass_filter
        # ★[2026-11-18 FIX] --bgm / --bgm-gain 之前**只 parse 不消费**（全文件 grep 不到 args.bgm
        #   的使用点），成片全程没有垫底音 ⇒ 违反 content-spec §3「全程 BGM −22~−26dB」。
        #   这里在烧字幕的同一次编码里混进去：BGM 循环补足片长、淡入 1s / 结尾淡出 2s，
        #   混音时长以人声轨为准（duration=first），不会把成片拖长。
        _bgm_ok = bool(bgm) and os.path.isfile(str(bgm))
        _ins = ["-i", merged]
        if _bgm_ok:
            _bgdur = max(0.0, _total - 2.0)
            _fc = (f"[0:v]{_vchain}[v];"
                   + _mix_chain("0:a", "1:a", _total, bgm_gain))
            _vcmd = ["-filter_complex", _fc, "-map", "[v]", "-map", "[a]"]
            _acmd = ["-c:a", "aac", "-b:a", "192k"]
            _ins += ["-stream_loop", "-1", "-i", os.path.abspath(str(bgm))]
        else:
            _vcmd = ["-vf", _vchain]
            _acmd = ["-c:a", "copy"]
        _r = run([FFMPEG, "-y"] + _ins + _vcmd +
                 _venc("medium", 18) + _acmd + [final_tmp],
                 900, cwd=_run_cwd)
        # ★[2026-10-27] run() 是 capture_output，失败时报错被吞掉，只看到"合成失败"无法定位。
        #   失败时把 ffmpeg 的 stderr 尾部打出来（Windows 字幕路径转义就是这么揪出来的）。
        if (not os.path.exists(final_tmp)) or os.path.getsize(final_tmp) <= 100000:
            _err = (_r.stderr or b"").decode("utf-8", "replace")[-1200:] if getattr(_r, "stderr", None) else ""
            print("   ffmpeg stderr 尾部:\n" + (_err or "(空)"))
            print("   filter: " + _vchain)
    else:
        # ★[2026-11-18] 不带字幕的分支也要吃 --bgm（同样原因：原来完全没用上）
        if bgm and os.path.isfile(str(bgm)):
            _d = audio_dur(merged) or 1.0
            _fc = _mix_chain("0:a", "1:a", _d, bgm_gain)
            run([FFMPEG, "-y", "-i", merged, "-stream_loop", "-1", "-i", os.path.abspath(str(bgm)),
                 "-filter_complex", _fc, "-map", "0:v", "-map", "[a]",
                 "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", final_tmp], 600)
        else:
            run([FFMPEG, "-y", "-i", merged, "-c", "copy", final_tmp], 300)

    # ★[2026-12-06] pro 模式再做一遍 EBU R128 精修：单遍 loudnorm 实测只到 -16.9 LUFS
    #   （目标 -14），短片上系统性偏小 2-3dB。两遍法只用 copy 视频流，成本约 1-2 秒。
    if (os.path.exists(final_tmp) and os.path.getsize(final_tmp) > 100000
            and os.environ.get("MV3_MIX", "classic").strip().lower()
            in ("pro", "studio", "1", "true", "on")):
        try:
            _loudness_trim(final_tmp, os.environ.get("MV3_LUFS", "-14"),
                           os.environ.get("MV3_TRUE_PEAK", "-1.5"))
        except Exception as _e:                              # noqa: BLE001
            print(f"   ⚠️ 响度精修跳过：{_e}")
    if os.path.exists(final_tmp) and os.path.getsize(final_tmp) > 100000:
        os.replace(final_tmp, out)
        perf("⑤ 烧字幕+输出完成")
        # ★meta json（2026-10-13）：落钩子类型，供按钩子做归因 / A/B
        _meta = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "script": md, "out": out, "size": f"{W}x{H}", "slide_mode": slide_mode,
            "voice": voice, "rate": rate, "pitch": pitch,
            # ★[2026-12-18] dur 是「最后一个章节」的时长（循环变量残留），写成 duration_s 会误导
            #   （friday 成片 1434s，meta 却写 93.47s，评分卡按 meta 比会得出错误结论）→ 改成实测成片时长
            "duration_s": round(audio_dur(out) or dur, 2),
            "n_slides": len(pngs), "n_segments": len(segs),
            "hook": {
                "kind": hook_kind, "sentence": hook_sentence, "badge": hook_badge,
                "matched": hook_matched, "forced": hook != "auto",
                "source": "口播稿【开场】段首句",
                "needs_rewrite": (not hook_matched),
                "targets": {"抖音": "2 秒跳出率 <30%", "TikTok": "合格播放 ≥5 秒",
                            "YouTube": "Intro = 前 30 秒后仍观看比例"},
                "kinds": list(HOOK_KINDS),
            },
            "mix": {"mode": os.environ.get("MV3_MIX", "classic"),
                    "target_lufs": os.environ.get("MV3_LUFS", "-14"),
                    "bgm_gain": bgm_gain},
            "sections": [{"section": sec, "chars": sum(len(x) for x in lines)}
                         for sec, lines in sections],
        }
        with open(out + ".meta.json", "w", encoding="utf-8") as _f:
            json.dump(_meta, _f, ensure_ascii=False, indent=1)
        print(f"🧾 meta: {out}.meta.json  钩子={hook_kind} matched={hook_matched}")
        print(f"✅ 成片 {out}  {os.path.getsize(out)/1e6:.1f}MB  {dur:.0f}s")
        REC.close()          # manifest 收尾：写 done 标记，闸门据此判断记录完整
        # ★2026-11-19 收尾清空临时目录（成片/ass/meta 已复制到 out 旁边，可安全清）
        #   加 --keep-tmp 或 MV3_KEEP_TMP=1 可保留排查。
        if not keep_tmp and not os.environ.get("MV3_KEEP_TMP"):
            try:
                import shutil as _sh2
                _sz = sum(os.path.getsize(os.path.join(tmpdir, f))
                          for f in os.listdir(tmpdir)
                          if os.path.isfile(os.path.join(tmpdir, f)))
                _sh2.rmtree(tmpdir, ignore_errors=True)
                os.makedirs(tmpdir, exist_ok=True)
                print(f"  🧹 已清空渲染临时目录 {tmpdir}（释放 {_sz/1e6:.0f}MB）")
            except Exception as _e:
                print(f"  ⚠ 临时目录清理失败：{_e}")
        return True
    print("❌ 合成失败")
    return False


def _nas_render_guard(script_path):
    """NAS 出片护栏 —— 2026-12-04 用户定规：视频渲染不在 NAS 本机跑。

    【为什么必须有这道闸】光在调用方切云端不够：本机仍有 10+ 个入口能直接跑
    make_video_v3.py（调试、单次手工、旧脚本），12-04 的 194 分片 xfade 就是这样把
    可用内存压到 415MB 致 NAS 重启；12-05 10:12 又有一条 153 段本地渲染跑到
    「🖼 图文帧 1/12」就被系统杀掉（cache/scratch/render_1205_v4.log 断在此处）。
    判据：入口有 10 个，逐个加闸必然漏 ⇒ 闸门放在渲染器自身（改一处覆盖全部）。

    【放行条件】任一成立即放行：
      ① MV3_CLOUD=1 —— 在 Modal 容器里跑（modal_render_video.py 注入）
      ② MV3_ALLOW_LOCAL=1 —— 显式人工解锁（调试用）
      ③ MemTotal ≥ 12GB —— 不是 NAS（NAS 7.7GB；Modal 容器 16GB）
      ④ 分片数 ≤ LOCAL_SEG_CAP（默认 40）—— 小片残留能力，够封面/样片验证
    【拒绝时】退出码 3，调用方据此转云端（mv3_cloud.sh），不静默降级。
    """
    if os.environ.get("MV3_CLOUD") == "1" or os.environ.get("MV3_ALLOW_LOCAL") == "1":
        return
    if os.name == "nt":                                 # Windows 兜底机（家庭/工作电脑）不是 NAS
        return
    mem_gb = 0.0
    if sys.platform == "darwin":                        # ★[2026-12-13] macOS 没有 /proc/meminfo
        try:
            import subprocess as _sp
            mem_gb = int(_sp.run(["/usr/sbin/sysctl", "-n", "hw.memsize"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()) / 1073741824.0
        except Exception:                               # noqa: BLE001
            mem_gb = 0.0
    else:
        try:
            with open("/proc/meminfo", encoding="utf-8") as f:
                mem_gb = int(f.readline().split()[1]) / 1048576.0
        except Exception:                               # noqa: BLE001
            mem_gb = 0.0
    if mem_gb >= 12.0:
        return                                          # 不是 NAS（云容器/工作站）
    cap = int(os.environ.get("LOCAL_SEG_CAP", "40"))
    try:
        nseg = sum(len(lines) for _, lines in parse_script(script_path))
    except Exception:                                   # noqa: BLE001
        nseg = 0
    if nseg <= cap:
        return
    print(
        f"🚫 拒绝本机渲染：本机内存 {mem_gb:.1f}GB（NAS）· {nseg} 段 > 上限 {cap} 段\n"
        f"   理由：2026-12-04 194 分片 xfade 把可用内存压到 415MB → NAS 重启；12-05 又一条\n"
        f"        153 段本地渲染被系统杀掉。大渲染一律上云。\n"
        f"   改法：bash /opt/data/scripts/mv3_cloud.sh <src.md> <out.mp4> <WxH>\n"
        f"        （或 render_smart.sh / render_dispatch.sh，都默认云端）\n"
        f"   确需本机调试：MV3_ALLOW_LOCAL=1 bash ...",
        file=sys.stderr, flush=True,
    )
    sys.exit(3)


def main():
    # ═══ 全局出片串行锁（2026-12-04）═══════════════════════════════════════
    # 12-03 事故根因#6：publish_all.sh 两条 lane 各起一个 make_video_v3（各 ~700MB RSS）
    #   + 2 个 ffmpeg，1.4GB 内存把 swap 顶到 4.4GB，随后网关掉线、DSM 登录不上。
    # 判据：本脚本有 10 个调用方（bili_auto_publish / cron_*_pregen / publish_all / gh_weekly…），
    #   在调用方逐个加锁必然会漏 ⇒ 必须在**脚本自身**加（改一处覆盖全部调用方）。
    # 行为：拿不到锁就等（默认最多 1800s，可 RENDER_LOCK_WAIT 覆盖），等到就串行跑；
    #   超时则本轮跳过并退出 0（下次调度重跑，绝不因为排队失败而丢内容）。
    _lock_path = "/opt/data/state/render_video.lock"
    try:
        # ★[2026-12-05] import 必须放进 try：fcntl 是 Unix-only，Windows 兜底机（家庭/工作电脑）
        #   一 import 就 ModuleNotFoundError，整条兜底链路直接瘫（实测：家里机器 rc=1 秒退）。
        #   锁是「防并发」不是「必须」，拿不到就该继续渲染，不该让平台差异把出片打死。
        import fcntl
        os.makedirs(os.path.dirname(_lock_path), exist_ok=True)
        _lk = open(_lock_path, "w")
        _wait = float(os.environ.get("RENDER_LOCK_WAIT", "1800"))
        _deadline = time.time() + _wait
        _waited = False
        while True:
            try:
                fcntl.flock(_lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, OSError):
                if not _waited:
                    print(f"⏳ 已有出片任务在跑（{_lock_path} 被占），排队等待最多 {_wait:.0f}s",
                          file=sys.stderr, flush=True)
                    _waited = True
                if time.time() > _deadline:
                    print(f"⏸ 等出片锁超时 {_wait:.0f}s ⇒ 本轮跳过，下次调度重跑",
                          file=sys.stderr, flush=True)
                    return 0
                time.sleep(5)
        if _waited:
            print("▶ 出片锁已获得，开始渲染", file=sys.stderr, flush=True)
    except Exception as _e:                                    # noqa: BLE001
        # 锁本身出问题不能阻断出片（宁可并发也不要停更）
        print(f"⚠️ 出片锁初始化失败（{type(_e).__name__}: {_e}）⇒ 继续渲染", file=sys.stderr, flush=True)

    ap = argparse.ArgumentParser()
    ap.add_argument("script")
    ap.add_argument("out")
    ap.add_argument("--size", default="1920x1080")
    ap.add_argument("--slides", default=None)
    ap.add_argument("--slide-mode", default="chapter", choices=["chapter", "chunk"])
    ap.add_argument("--max-chars", type=int, default=0)
    # [2026-11-10 二改] 用户听完 14 个中文音色，认可 1/3/4/6 号，最终选 6 号云扬。
    # 云扬 = 专业播音腔，咬字最清楚、天然不拖音，且长视频不疲劳；
    # 短视频（抖音/视频号 ≤60s）用 3 号云健（激情）更有冲击力。
    # pitch 保持 +0Hz：云扬本音已偏低，升调会失真。
    ap.add_argument("--voice", default="zh-CN-YunyangNeural")
    ap.add_argument("--rate", default="+25%")
    ap.add_argument("--pitch", default="+0Hz")
    ap.add_argument("--subs", default="on", choices=["on", "off"])
    # [2026-10-07] 用户决定暂不加 AI 标识（后续有要求再加）⇒ 恢复为通用品牌水印参数。
    ap.add_argument("--brand", default="")
    # ★2026-11-10 新增：BGM 垫底（用户要求「经典老歌/电影感」，真歌会撞 B站 Content ID，
    #   改用 scripts/make_bgm.py 合成的原创怀旧垫底音）。
    #   默认 -22dB：人声 -3dB 左右，BGM 必须明显低于人声，只在潜意识层起作用。
    ap.add_argument("--bgm", default=None, help="背景音乐路径（wav/mp3），与烧字幕同一次编码完成")
    ap.add_argument("--bgm-gain", default="-22dB", help="BGM 音量（默认 -22dB，不抢人声）")
    ap.add_argument("--assets", default=None, help="图文分镜 JSON：章节名 -> {layout,title,sub,bullets,img,src,tag}")
    ap.add_argument("--hook-card", action="append", default=None, metavar="KIND:A|B|C",
                    help="封面式钩子卡，可重复 ≤3 次。kind=clash(两段对峙)/ask(反问)/num(数字)；"
                         "段用 | 分隔，第三段作说明行。例: --hook-card 'clash:1999 年 256MB|2026 年 288GB|26 年涨了 1128 倍'")
    ap.add_argument("--twist", default="on", choices=["on", "off"],
                    help="段尾打「反转·结论在最后」角标（默认 on）")
    ap.add_argument("--motion", default="off", choices=["on", "off"],
                    help="静态图缓慢推近动效（治「背景太单一」）")
    # ★前 3 秒钩子类型（2026-10-13）：auto=按开场首句判定；也可强制指定三种之一
    ap.add_argument("--hook", default="auto", choices=["auto"] + list(HOOK_KINDS),
                    help="开场钩子类型；默认 auto 按首句判定")
    a = ap.parse_args()
    _nas_render_guard(a.script)          # ★[2026-12-05] NAS 上大渲染一律拒绝，转云端
    W, H = (int(x) for x in a.size.lower().split("x"))
    mc = a.max_chars or (18 if a.slide_mode == "chunk" else 60)
    ok = make_video(a.script, a.out, W, H, a.slides, a.slide_mode, mc,
                    a.voice, a.rate, a.pitch, a.subs == "on", a.brand, assets=a.assets,
                    hook=a.hook, motion=(a.motion == "on"),
                    bgm=a.bgm, bgm_gain=a.bgm_gain,
                    hook_cards=a.hook_card, twist=(a.twist == "on"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()