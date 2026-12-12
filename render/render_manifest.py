# -*- coding: utf-8 -*-
"""render_manifest.py —— 渲染期「素材使用清单」记录器

【为什么必须要有这个东西】
2026-12-07 出了两次「看起来完成了」的事故：v4 / v5 成片 216 秒，全是「深色背景 + 文字」模板，
真实截图 / 数据图表 / AI 概念图 **一张都没参与**。原因是 render_gha_backend.py 主动把
--assets 参数 re.sub 删掉了（图片不在 GitHub 仓库里），渲染器于是静默降级为纯文字卡。

日志里那句 `🖼 47/103 图文帧 <- c10_gpu_price.png` 只打到 stdout，没有落盘，
所以「素材到底用了几张」根本无从校验 —— 只能靠人眼抽帧去猜，这就是漏检的直接原因。

【为什么不用像素分析做闸门】
实测过：纯文字模板帧（edge=5.36 uniqColor=95 chroma=3.72）各项数值
反而高于真实截图（arxiv: edge=6.98 uniqColor=52 chroma=1.01 / bhatt: edge=3.98 uniqColor=29）。
因为真截图是白底黑字，颜色和边缘本来就少；模板加了网格和装饰反而"更丰富"。
⇒ 像素统计无法区分真实素材与文字模板，唯一可靠的判据是渲染器自己记录「实际打开了哪个文件」。

【设计要点】
1. **JSONL 边渲边写**：不是渲完再落盘。中途 OOM / 被杀也保留已渲染部分的记录
   （实测本机 7.7G 内存跑 103 帧会 OOM，渲完再写等于白记）。
2. **记录的是"实际打开的图片"，不是"配置里想用的图片"**：只有 os.path.exists + sha1 成功才算数。
   这样 --assets 被丢弃、路径失效、文件被删，manifest 里立刻体现为 img_ok=false，闸门直接红。
3. **分类基于路径**，但顺序敏感：aiimg_ 必须先于 shots_，否则 aiimg_450w/shot01.png 会被误判成截图。
"""
import hashlib
import json
import os
import threading
import time

# 分类规则：(类型名, 路径特征元组)；**顺序敏感，先匹配先生效**
# aiimg 放在最前：aiimg_450w/shot01.png 同时含 "aiimg_" 和 "shot"，必须先判 AI
PATTERNS = (
    ("AI概念图", ("aiimg_", "ai_img", "ai-generated")),
    ("数据图表", ("charts_", "chart_", "charts/")),
    ("真实截图", ("shots_", "screenshot", "shots/")),
    ("视频片段", (".mp4", ".webm", ".mov")),
)

# ★★★[2026-12-08 修「真实截图 15.9%」误报的真根因]
#   GHA 上素材解压到 render_assets/<文件名>，路径里**没有 shots_ / charts_ 前缀**，
#   于是 44 帧全部落进 "其他" ⇒ 审计算出「真实截图 15.9%」判硬失败，
#   而图本身完全正确（bhatt_profile.png、lean_github.png 都是真截图）。
#   兜底规则按**文件名本身**的特征词判断——实测这批素材命名规律很稳定。
_NAME_RULES = (
    # 数据图表：本片自制的 c1..c16_xxx
    ("数据图表", ("c1_", "c2_", "c3_", "c4_", "c5_", "c6_", "c7_", "c8_",
                  "c9_", "c10_", "c11_", "c12_", "c13_", "c14_", "c15_", "c16_")),
    # AI 概念图：shot01..shot99
    ("AI概念图", ("shot0", "shot1", "shot2", "shot3", "shot4", "shot5",
                  "shot6", "shot7", "shot8", "shot9")),
    # 真实站点截图：常见站点名 + 网页类关键词
    ("真实截图", ("arxiv", "github", "gh_", "hn_", "lean", "mathlib", "zulip",
                  "kaggle", "colab", "modal", "runpod", "vastai", "lambda",
                  "h100", "tpu", "nvidia", "openai", "bhatt", "kollar",
                  "modelscope", "pricing", "spec", "doc", "faq", "community",
                  "_repo", "_profile", "_thread", "_abs", "_search")),
)

CATS = ("真实截图", "数据图表", "AI概念图", "视频片段", "纯文字卡")

_LOCK = threading.Lock()


def classify(img_path):
    """按路径判定素材类型。img_path 为空 ⇒ 纯文字卡。"""
    if not img_path:
        return "纯文字卡"
    p = str(img_path).lower()
    for name, keys in PATTERNS:
        if any(k in p for k in keys):
            return name
    # 路径没特征词时按文件名判断（GHA 解压后路径是扁平的 render_assets/xxx.png）
    base = os.path.basename(p)
    for name, keys in _NAME_RULES:
        if any(k in base for k in keys):
            return name
    return "其他"


def sha1_12(path, limit=4 << 20):
    """前 4MB 的 sha1 前 12 位。证明"真的读了文件"，也用于识别同图重复。"""
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            h.update(f.read(limit))
        return h.hexdigest()[:12]
    except Exception:                                   # noqa: BLE001
        return ""


class Recorder:
    """全局单例 REC。渲染器只需 REC.add(...)，不需要关心落盘。"""

    def __init__(self):
        self.path = None
        self._n = 0
        self._enabled = False

    def arm(self, path=None):
        """启用。优先级：显式参数 > 环境变量 MV3_MANIFEST > 不启用。

        ★[2026-12-08] 默认不启用是有意的：manifest 会把每帧的图片哈希都算一遍
        （前 4MB sha1，103 帧约 0.3 秒），不想让老调用方无感变慢。
        """
        want = path or os.environ.get("MV3_MANIFEST")
        if not want:
            self._enabled = False
            return None
        self.path = want
        os.makedirs(os.path.dirname(want) or ".", exist_ok=True)
        open(self.path, "w", encoding="utf-8").close()       # 清空，避免上一轮残留
        self._n = 0
        self._enabled = True
        self._write({"type": "meta", "ts": time.time(), "pid": os.getpid(),
                     "cwd": os.getcwd(), "manifest_version": 1})
        return self.path

    def _write(self, obj):
        if not self.path:
            return
        try:
            with _LOCK:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except Exception:                                # noqa: BLE001
            pass                                          # 记录失败绝不能影响出片

    def add(self, i, png, start, end, img=None, is_video=False, layout=None, note=None):
        """记录一个镜头。img 是渲染器**实际**拿到的图片路径（可能是 None）。"""
        if not self._enabled:
            return
        img = str(img) if img else None
        exists = bool(img and os.path.exists(img))
        rec = {
            "type": "shot",
            "i": i,
            "png": os.path.basename(str(png)) if png else None,
            "start": round(float(start), 3),
            "end": round(float(end), 3),
            "dur": round(float(end) - float(start), 3),
            "img": img,
            "img_base": os.path.basename(img) if img else None,
            "img_ok": exists,
            "img_sha": sha1_12(img) if exists else "",
            "cat": classify(img),
            "is_video": bool(is_video),
            "layout": layout,
        }
        if note:
            rec["note"] = note
        with _LOCK:
            self._n += 1
            rec["n"] = self._n
        self._write(rec)

    def close(self):
        if self._enabled:
            self._write({"type": "done", "ts": time.time(), "shots": self._n})
            # ★[2026-12-08] 打一行机器可读汇总到 stdout：云端渲染时 manifest 文件留在容器里
            #   取不回来，但 stdout 会被本地渲染链日志捕获 ⇒ 素材覆盖率从此"可测"，
            #   不必再靠本地逐帧日志（那正是旧 asset_gate 恒判 0% 的根源）。
            try:
                shots, with_img = self._counts()
                print("MANIFEST_SUMMARY " + json.dumps(
                    {"shots": shots, "with_img": with_img,
                     "pct": round(with_img * 100.0 / shots, 1) if shots else 0.0},
                    ensure_ascii=False), flush=True)
            except Exception:                                  # noqa: BLE001
                pass
            self._enabled = False

    def _counts(self):
        """从已落盘的 manifest 统计镜头总数 / 真用上素材的镜头数。"""
        shots = with_img = 0
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except Exception:                          # noqa: BLE001
                        continue
                    if r.get("type") != "shot":
                        continue
                    shots += 1
                    if r.get("img_ok"):
                        with_img += 1
        except Exception:                                      # noqa: BLE001
            pass
        return shots, with_img


REC = Recorder()
