#!/usr/bin/env python3
"""news_slide.py —— AI/资讯类视频幻灯片渲染（深色科技风，支持真图：截图/插图/架构图）

为什么单独一个文件：make_video_v3.py 的 render_slide 只会画纯文字（系统介绍视频够用），
资讯类视频要放 GitHub 卡片、README 架构图、项目截图。v3 保持不动（可回滚），
由 v3 的 --assets 参数按需路由到这里。

对外只有一个函数：
  render(png, W, H, spec, brand="") -> None
spec = {
  "title":   主标题（大）,
  "sub":     副标题（中）,
  "bullets": [要点1, 要点2, ...],       # 可选，替代 sub
  "img":     "/path/x.png",            # 可选，真图
  "src":     "数据来源 GitHub API",     # 底部来源标注（图有来源必须标）
  "tag":     "GitHub 热门项目",         # 右上角角标
  "layout":  "text"|"full"|"split"|"vertical"   # 可选，缺省按图片比例自动判断
}
"""
import os
import sys
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

# ---------------------------------------------------------------- 主题
BG = (13, 17, 23)
PANEL = (22, 27, 34)
BORDER = (48, 54, 61)
FG = (230, 237, 243)
DIM = (139, 148, 158)
ACCENT = (88, 166, 255)

# 最近一次绘制的大数字框（供 news_slide_anim.py 对齐动画层）
LAST_BIG_BOX: dict = {}
GREEN = (63, 185, 80)
ORANGE = (210, 153, 34)

FONT_CANDIDATES = [
    "/opt/data/fonts/LXGWWenKaiLite-Regular.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]
_FONT = None


def font_path():
    global _FONT
    if _FONT is None:
        # ★[2026-10-27] 允许 VIDEO_FONT 覆盖：Windows 上字体不在上面这些 Linux 路径里
        #   （家庭电脑渲染时提示 "缺中文字体"，就是因为硬编码了 Linux 路径）
        _env = os.environ.get("VIDEO_FONT", "").strip()
        if _env and os.path.exists(_env):
            _FONT = _env
            return _FONT
        for p in FONT_CANDIDATES:
            if os.path.exists(p):
                _FONT = p
                break
        else:
            raise RuntimeError("缺中文字体")
    return _FONT


_cache = {}


def F(size):
    if size not in _cache:
        _cache[size] = ImageFont.truetype(font_path(), size)
    return _cache[size]


# ---------------------------------------------------------------- 工具
def ellipsis(text, fnt, max_w):
    """超宽就截断加省略号（宁可截断也不出画）"""
    d = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    if d.textlength(text, font=fnt) <= max_w:
        return text
    while text and d.textlength(text + "…", font=fnt) > max_w:
        text = text[:-1]
    return text + "…"


_NUMCH = "0123456789.,%$→"
# ASCII 词字符：折行时**不得**从中间断开（实测 `state.db` 被断成 `state.d` / `b 2.7G`，
# 以及 URL、`v0.21.6 → v0.22.2` 这类 token 被腰斩 —— 幻灯片上非常显眼）
_ASCIIW = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-+/@:%#~")


def wrap(text, fnt, max_w, max_lines=3):
    """按像素宽度折行，最多 max_lines 行。

    [2026-09-22 FIX] 旧版到宽度就断，会把 "25 倍" 断成 "贵 2"/"5 倍"、
    "3 次提交" 断成 "仅 3"/"次提交" —— 幻灯片正文里数字被腰斩。
    现在：若断点两侧都是数字字符，把整个数字整体挪到下一行。
    """
    d = ImageDraw.Draw(Image.new("RGB", (4, 4)))
    lines, cur = [], ""
    for ch in str(text):
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if d.textlength(cur + ch, font=fnt) > max_w and cur:
            if ch in _NUMCH and cur[-1] in _NUMCH:
                k = len(cur)
                while k > 0 and cur[k - 1] in _NUMCH:
                    k -= 1
                if k > 0:                       # 整个数字移到下一行
                    lines.append(cur[:k])
                    cur = cur[k:] + ch
                    continue
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = ellipsis(lines[-1] + "…", fnt, max_w)
    return lines


def round_mask(size, radius):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, size[0] - 1, size[1] - 1],
                                        radius=radius, fill=255)
    return m


def paste_round(canvas, img, box, radius=22, border=BORDER, bw=2):
    """等比缩放图片塞进 box（居中），圆角 + 描边"""
    x0, y0, x1, y1 = box
    bw_ = x1 - x0
    bh_ = y1 - y0
    im = img.convert("RGB")
    r = min(bw_ / im.width, bh_ / im.height)
    nw, nh = max(1, int(im.width * r)), max(1, int(im.height * r))
    im = im.resize((nw, nh), Image.LANCZOS)
    px = x0 + (bw_ - nw) // 2
    py = y0 + (bh_ - nh) // 2
    canvas.paste(im, (px, py), round_mask((nw, nh), radius))
    ImageDraw.Draw(canvas).rounded_rectangle([px, py, px + nw - 1, py + nh - 1],
                                             radius=radius, outline=border, width=bw)
    return px, py, nw, nh


def chip(d, xy, text, fnt, fg=FG, bg=PANEL, pad=(22, 12), radius=18, outline=BORDER):
    """圆角小标签，返回右边界 x"""
    x, y = xy
    tw = d.textlength(text, font=fnt)
    th = fnt.size
    d.rounded_rectangle([x, y, x + tw + pad[0] * 2, y + th + pad[1] * 2],
                        radius=radius, fill=bg, outline=outline, width=2)
    d.text((x + pad[0], y + pad[1] - 2), text, font=fnt, fill=fg)
    return x + tw + pad[0] * 2


def head(d, W, H, tag, brand, k=1.0):
    """左上 brand + 右上角标"""
    m = int(W * 0.05)
    if brand:
        # ★[2026-12-08] DIM 太暗，实测 vision 判定「几乎与背景融合、显得脏」。
        #   换成 (122,132,148)：比正文暗一档但仍清晰可读。
        d.text((m, int(H * 0.045)), brand, font=F(int(30 * k)), fill=(122, 132, 148))
    if tag:
        fnt = F(int(30 * k))
        tw = d.textlength(tag, font=fnt)
        x = W - m - tw - 30
        d.rounded_rectangle([x, int(H * 0.038), W - m, int(H * 0.038) + 52],
                            radius=26, fill=PANEL, outline=ACCENT, width=2)
        d.text((x + 15, int(H * 0.038) + 9), tag, font=fnt, fill=ACCENT)


def foot(d, W, H, text, k=1.0):
    if text:
        d.text((int(W * 0.05), H - int(H * 0.175)), text, font=F(int(27 * k)), fill=DIM)


# ---------------------------------------------------------------- 版式
def layout_text(canvas, W, H, spec, k=1.0):
    """纯文字帧：开场/观点/结尾。支持 title + bullets（或 sub 兜底）。
    注意：旧版只画 title/sub，会静默丢弃 bullets —— 2026-09-22 修复。"""
    d = ImageDraw.Draw(canvas)
    tsize, ssize = int(96 * k), int(40 * k)
    tfont, sfont = F(tsize), F(ssize)
    tlines = wrap(str(spec.get("title") or ""), tfont, int(W * 0.80), max_lines=3)
    items = spec.get("bullets") or ([spec["sub"]] if spec.get("sub") else [])
    items = items[:5]
    blines = []
    for it in items:
        for j, ln in enumerate(wrap(str(it), sfont, int(W * 0.70), max_lines=2)):
            blines.append((ln, j == 0))
    th = len(tlines) * int(112 * k)
    bh = sum(int(52 * k) for _ in blines) + int(18 * k) * max(len(items) - 1, 0)
    gap = int(H * 0.035) if blines else 0
    total_h = th + gap + bh
    y = max((H - total_h) // 2, int(H * 0.14))
    x = int(W * 0.10)
    d.rectangle([int(W * 0.075), y + int(6 * k), int(W * 0.075) + 8,
                 y + min(total_h, int(H * 0.40))], fill=ACCENT)
    ty = y
    for ln in tlines:
        d.text((x, ty), ln, font=tfont, fill=FG)
        ty += int(112 * k)
    if blines:
        ty += gap
        for ln, first in blines:
            if first:
                d.ellipse([x + 2, ty + int(ssize * 0.45),
                           x + int(14 * k) + 2, ty + int(ssize * 0.45) + int(14 * k)], fill=ACCENT)
            d.text((x + int(46 * k), ty), ln, font=sfont, fill=DIM)
            ty += int(52 * k)
    return canvas


def _draw_big_number(d, x, y, max_w, big, k=1.0):
    """左栏核心数字：超大数字 + 小单位 + 一行语境。

    ★[2026-12-05 新增] 用户要求「左侧不留白，直接根据文本和数据生成动态 PPT 视图」。
      左栏原来只有标题 + 圆点要点，视觉重心全压在右侧截图上，显得空。
      数据卡把**结论性数字**放大成视觉焦点（350亿 / 26.4% / 3000亿），
      这是资讯视频最有说服力的元素 —— 而且数字是从稿件原文抽的，不是编的。

    版式：数字与单位**基线对齐**，数字字号按 bit 长度自适应（"9.5" vs "8000"）。
    """
    global LAST_BIG_BOX
    val = str(big.get("value") or "").strip()
    unit = str(big.get("unit") or "").strip()
    ctx = str(big.get("context") or "").strip()
    label = str(big.get("label") or "").strip()
    if not val:
        return y
    # ★[2026-12-05] draw=False：只占位不落笔。动画层需要一张**不含数字的纯底图**
    #   （news_slide_anim 逐帧在上面重绘数字），但如果直接把 big 从 spec 删掉，
    #   下方要点会整体上移、数字坐标就对不上了 —— 所以留一个「隐形」分支。
    if big.get("draw") is False:
        n0 = len(val)
        base0 = 168 if n0 <= 3 else (140 if n0 <= 4 else (116 if n0 <= 5 else 96))
        v0 = int(base0 * k)
        if label:
            y += int(int(34 * k) * 1.42)
        # ★ 占位分支同样要登记坐标，否则 news_slide_anim 拿不到数字该画在哪
        LAST_BIG_BOX = {"x": x, "y": y, "w": 0, "h": v0,
                        "unit": unit, "label": label, "vsize": v0}
        y += int(v0 * 1.06) + int(22 * k)
        if ctx:
            c0 = int(30 * k)
            y += int((c0 + 12) * k) * 2
        return y + int(18 * k)

    # ★[2026-12-05] 数字上方先画标签（"通过率"/"净投放"/"参数"）。
    #   vision 指出：没有标签时观众要先读下面那行说明才知道 26.4% 是什么，
    #   而说明句里还有 9.5%、95.7% 抢注意力 ⇒ 语义断链。
    if label:
        lsize = int(34 * k)
        d.text((x, y), label, font=F(lsize), fill=(150, 170, 190))
        y += int(lsize * 1.42)

    # 字号自适应：数字越长越小，保证不溢出左栏
    n = len(val)
    base = 168 if n <= 3 else (140 if n <= 4 else (116 if n <= 5 else 96))
    vsize = int(base * k)
    vfont = F(vsize)
    while vsize > int(64 * k) and d.textlength(val, font=vfont) > max_w * 0.92:
        vsize -= 8
        vfont = F(vsize)

    # 数字用强调色（ACCENT），与白标题形成层级
    d.text((x, y), val, font=vfont, fill=ACCENT)
    vw = d.textlength(val, font=vfont)

    # ★[2026-12-05] 记录大数字的绘制框，供 news_slide_anim.py 做「数字滚动」动画层时
    #   精确对齐（动画层必须和静态排版落在同一坐标，否则数字会跳位）。
    LAST_BIG_BOX = {"x": x, "y": y, "w": int(vw), "h": int(vsize),
                    "unit": unit, "label": label, "vsize": int(vsize)}

    if unit:
        usize = int(vsize * 0.42)
        ufont = F(usize)
        # 单位与数字底部对齐（数字基线约在 y + vsize*0.98）
        d.text((x + vw + int(10 * k), y + int(vsize * 0.52)), unit,
               font=ufont, fill=ACCENT)
        uw = d.textlength(unit, font=ufont)
    else:
        uw = 0

    # 数字下方一条强调线
    ly = y + int(vsize * 1.06)
    d.rectangle([x, ly, x + min(int(max_w * 0.62), int((vw + uw) * 1.02)),
                 ly + max(3, int(4 * k))], fill=ACCENT)

    y = ly + int(22 * k)
    # 语境一行（灰）
    if ctx:
        csize = int(30 * k)
        for ln in wrap(ctx, F(csize), max_w, max_lines=2):
            d.text((x, y), ln, font=F(csize), fill=DIM)
            y += int((csize + 12) * k)
    return y + int(18 * k)


def _title_block(d, x, y, max_w, spec, k=1.0, tsize=64, ssize=36, gap=26):
    """左栏：标题 + 要点/副标题

    ★2026-10-23 孤字规避：wrap(max_lines=2) 会把「Claude 有了自己的电脑」断成
      「Claude 有了自己的」/「电脑」——末行两个字孤悬，很难看。
      末行不足首行 45% 时逐档缩字号重排，取第一个能让两行长度接近的字号。
    """
    title = str(spec.get("title") or "")
    _ts = int(tsize * k)
    tfont = F(_ts)
    tlines = wrap(title, tfont, max_w, max_lines=2)
    if len(tlines) == 2 and len(tlines[1]) < len(tlines[0]) * 0.45:
        for sz in range(_ts - 4, max(int(_ts * 0.62), 20), -4):
            trial = wrap(title, F(sz), max_w, max_lines=2)
            if len(trial) == 1 or (len(trial) == 2 and len(trial[1]) >= len(trial[0]) * 0.45):
                tfont, tlines, _ts = F(sz), trial, sz
                break
    for ln in tlines:
        d.text((x, y), ln, font=tfont, fill=FG)
        y += int((_ts + 16) * k)
    y += int(gap * k)
    # ★[2026-12-05] 标题下方插核心数字卡（左栏填满的关键）
    _big = spec.get("big")
    if isinstance(_big, dict) and str(_big.get("value") or "").strip():
        y = _draw_big_number(d, x, y, max_w, _big, k)
    items = spec.get("bullets") or ([spec["sub"]] if spec.get("sub") else [])
    # src 与 sub 重复时（都填域名）只画一次，避免左下角重复
    if spec.get("src") and str(spec.get("src")).strip() == str(spec.get("sub") or "").strip():
        items = spec.get("bullets") or []
    for it in items[:5]:
        for j, ln in enumerate(wrap(str(it), F(int(ssize * k)), max_w - int(46 * k), max_lines=2)):
            if j == 0:
                d.ellipse([x + 2, y + int(ssize * 0.45), x + int(14 * k) + 2,
                           y + int(ssize * 0.45) + int(14 * k)], fill=ACCENT)
            d.text((x + int(46 * k), y), ln, font=F(int(ssize * k)), fill=DIM)
            y += int((ssize + 16) * k)
        y += int(20 * k)
    return y


def full_blur_bg(canvas, img, W, H, blur=46, dim=0.38):
    """全画布铺「同一张截图的模糊压暗版」当底。

    ★[2026-12-05 新增] 为什么横版必须要有这个：
      vision 抽帧实测 layout_split 的画面**空白占 40~50%**（左栏一行标题 +
      右侧一块截图，中间和左下大片纯黑），观感就是「PPT 贴图」。
      竖版 layout_vertical 早就用 paste_fill_blur 解决了，横版漏了。
      做法：用**截图本身**做整屏 cover 模糊（不伪造任何内容），压暗到 dim，
      空白立刻变成「有意境的背景」，同时把视线压到清晰的主体上。

    ★ dim 取值踩坑：第一版用 0.20，vision 复核说「背景仍像纯黑、看不出是图」
      ⇒ 等于白做。0.38 才能让模糊内容可辨识，同时不抢主体。
    """
    im = img.convert("RGB")
    r = max(W / im.width, H / im.height)
    bg = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))), Image.LANCZOS)
    bg = bg.filter(ImageFilter.GaussianBlur(blur))
    bg = ImageEnhance.Brightness(bg).enhance(dim)
    canvas.paste(bg, ((W - bg.width) // 2, (H - bg.height) // 2))
    return canvas


def layout_split(canvas, W, H, spec, k=1.0):
    """左文右图：README 架构图/演示图这类非 16:9 的图

    ★2026-10-15 修复（vision 抽帧核验发现两处被烧入字幕压住）：
      ① 图 box 底边原为 H-0.135H=934，而底部字幕带约从 y≈940 起 ⇒ **必然压住图内底部**。
      ② src 由 foot() 画在 (W*0.05, H-0.175H=891) 左下角 —— 紧贴字幕带上方，
         实测被 2 行字幕盖掉 ⇒ 项目链接看不见。
      现改为：图底边收到 H-0.175H；src 移进**左栏下部**（H*0.72，远离字幕带）。

    ★2026-10-23 图区放大（用户要求「横版里的截图放大一些」）：
      文字栏 0.40W → 0.32W，图区起点相应左移、上沿抬高（0.16H → 0.145H）、
      下沿仍留 0.155H 给烧入字幕。1920×1080 下实测图区 902×734 → 1093×756（面积 +22%），
      左栏仍有 614px 放标题，三行标题不挤。
    """
    d = ImageDraw.Draw(canvas)
    m = int(W * 0.05)
    top = int(H * 0.085)
    # ★★[2026-12-08 用户反馈「截图再增大一些」] 0.26W → **0.22W**；
    #   1920 下文字栏 499→422px（三行 26px 标题仍放得下），图区宽 1191→1268（+6.5%）。
    #   配合上沿 0.125H→0.105H、下沿 0.145H→0.128H，图区高 788→828（+5.1%）。
    left_w = int(W * 0.17)
    # ★★[2026-12-07 用户反馈] 「图片可以放大一些，自己加的文字可以放在空白处」
    #   左栏 0.40W → 0.32W → **0.26W**：1920 下文字栏 614px（三行标题仍放得下 26px 内），
    #   图区从 1093×756 提到 1218×784（面积 +16%）。文字栏再窄就压标题了，0.26 是下限。
    #   同时把 top 抬到 0.125H、底边收到 0.145H —— 图区上下各多出 20px，
    #   截图里的页眉和页脚细节更容易看清，这正是用户要「放大」的真实目的。
    # ★[2026-12-05] 先铺全屏模糊底（用这张截图自己），消灭 40~50% 的纯黑空白。
    _im = Image.open(spec["img"])
    full_blur_bg(canvas, _im, W, H)
    d = ImageDraw.Draw(canvas)
    _title_block(d, m, top, left_w, spec, k)
    if spec.get("src"):
        # ★[2026-11-04] 长仓库名（如 deepseek-ai/dsh-superagent-prototype）在 28px 下超出
        #   左栏 0.32W 会被 ellipsis() 砍成「…-pro…」，违反「页眉必须有完整仓库链接」的验收红线。
        #   改为先逐档缩字号（最小 16k），仍放不下才省略 —— 优先保证链接完整可读。
        _src = str(spec["src"])
        _fs = int(28 * k)
        while _fs > int(16 * k) and d.textlength(_src, font=F(_fs)) > left_w:
            _fs -= 2
        d.text((m, int(H * 0.72)), ellipsis(_src, F(_fs), left_w),
               font=F(_fs), fill=(96, 138, 178))
    # 1920×1080 实测：x 460→1824（宽 1364 = 画面 71%）、y 92→972（高 880 = 81%）。
    # 截图比例 16:10≈1.60，框 1364/880≈1.55 ⇒ 几乎无留白。
    box = [m + left_w + int(W * 0.018), top, W - m, H - int(H * 0.100)]
    # ★★★[2026-12-08 用户「截图再增大一些」] 横版一直用 paste_round = **contain**
    #   （等比塞进 box，比例不符时四周大片留白）⇒ 实测截图只占画面 30%，用户嫌小。
    #   竖版早就用 paste_fill_blur（模糊底铺满 + 清晰图叠加），横版漏了。
    #   改用它：框内 100% 有内容，清晰图占 box 98%；
    #   压暗 0.34→0.18（0.34 会让截图里的浅灰小字看不清）。
    paste_fill_blur(canvas, Image.open(spec["img"]), box, dim=0.18, sharp_ratio=0.98)
    return canvas


def layout_full(canvas, W, H, spec, k=1.0):
    """上图下文：项目卡片这类 16:9 成品图（图占主体，标题一行）

    ★2026-10-15 重排（vision 抽帧核验后修）：
      旧版 title/sub 在 y=H*0.115，src 由 foot() 画在 y=H-0.175H=891，
      而图 box 底边到 y=934 ⇒ **src 被画在图上**、再被 ffmpeg 烧入的底部字幕盖住，
      项目链接永远看不清。现改为：title/sub/**src 全部收进页眉块**（左上），
      图 box 下移并把底边收到 H-0.145H，给烧入字幕留出安全区。
    """
    d = ImageDraw.Draw(canvas)
    m = int(W * 0.05)
    y = int(H * 0.105)
    # ★★★[2026-12-08 用户「截图再增大一些」] 页眉原占 0.105H+74+46+40 ≈ 245px，
    #   把图区挤到只有 664px 高 ⇒ 截图 ar≈1.6 时宽度被高度限制，只能占画面 55%。
    #   压紧页眉（标题 58→48、副题 34→28、来源 28→24，行距同比）⇒ 页眉降到 186px，
    #   省下的 60px 全给图区。三行信息一个都不删。
    d.text((m, y), ellipsis(str(spec.get("title") or ""), F(int(48 * k)), int(W * 0.62)),
           font=F(int(48 * k)), fill=FG)
    y += int(60 * k)
    if spec.get("sub"):
        d.text((m, y), ellipsis(str(spec["sub"]), F(int(28 * k)), int(W * 0.62)),
               font=F(int(28 * k)), fill=DIM)
        y += int(38 * k)
    if spec.get("src"):          # 来源/项目地址：页眉内，不与图/字幕打架
        d.text((m, y), ellipsis(str(spec["src"]), F(int(24 * k)), int(W * 0.62)),
               font=F(int(24 * k)), fill=(96, 138, 178))
        y += int(34 * k)
    # ★★[2026-12-07 用户反馈] 图再放大：起点 0.29H → **0.22H**、底边 0.175H → 0.155H，
    #   1920×1080 下 full 版图区从 1728×572 提到 1728×666（面积 +16%）。
    #   页眉三行（title/sub/src）实测占到 y≈0.21H，所以 0.22H 是「不压页眉」的下限。
    # 1920×1080 实测：y 167→956（高 789）⇒ ar1.6 的截图宽 1262 = 画面 **66%**（原 55%）
    box = [m, max(int(H * 0.155), y + int(8 * k)), W - m, H - int(H * 0.115)]
    # ★ 同上：横版 full 布局也从 contain 改铺满，图区上探 0.22H→0.20H、下探 0.155H→0.140H
    #   fit_width=True ⇒ 按宽撑满（1920 下 1728×0.96 = 1659px = 画面 86%），上下居中裁切
    paste_fill_blur(canvas, Image.open(spec["img"]), box, dim=0.18,
                    sharp_ratio=0.96, fit_width=True)
    return canvas


def paste_fill_blur(canvas, img, box, radius=30, dim=0.34, sharp_ratio=0.96, fit_width=False):
    """把图**铺满** box：底层=同一张图的模糊压暗版（aspect-fill），上层=清晰原图居中（contain）。

    ★[2026-10-15] 为什么：竖版图区接近方形（0.46H×整宽），而网页截图多为宽扁 4~5:1。
      直接 contain 会按高度缩到很小、四周大片黑边 —— vision 抽帧实测 4/10
      （「卡片宽 900 但高仅 155、上下各留 400px 空洞」）。
      用**同一张图**做模糊底：既不空、又不会伪造内容（底图就是这张截图的放大模糊）。
    """
    x0, y0, x1, y1 = box
    bw_, bh_ = x1 - x0, y1 - y0
    im = img.convert("RGB")
    r = max(bw_ / im.width, bh_ / im.height)          # cover
    bg = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))), Image.LANCZOS)
    bg = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(radius))).enhance(dim)
    canvas.paste(bg, (x0 - (bg.width - bw_) // 2, y0 - (bg.height - bh_) // 2))
    # ★★★[2026-12-08] fit_width=True 时**按宽度撑满**，高度溢出部分裁掉。
    #   原来的 min(...) 是 contain：宽扁截图受框高限制，永远撑不满宽度
    #   （实测图区 1728px 宽，截图只画到 1098px = 画面 57%，用户连续两次嫌小）。
    #   网页截图顶部是导航栏、底部是页脚，裁掉不影响信息 ⇒ 按宽撑满才看得清。
    if fit_width:
        r2 = bw_ * sharp_ratio / im.width
    else:
        r2 = min(bw_ * sharp_ratio / im.width, bh_ * sharp_ratio / im.height)   # contain
    nw, nh = max(1, int(im.width * r2)), max(1, int(im.height * r2))
    _sharp = im.resize((nw, nh), Image.LANCZOS)
    if fit_width and nh > bh_:
        # 垂直居中裁切：上下各切掉同样多，保留中间主体
        _top = (nh - bh_) // 2
        _sharp = _sharp.crop((0, _top, nw, _top + bh_))
        nw, nh = _sharp.size
    sx, sy = x0 + (bw_ - nw) // 2, y0 + (bh_ - nh) // 2
    canvas.paste(_sharp, (sx, sy), round_mask((nw, nh), 18))
    ImageDraw.Draw(canvas).rounded_rectangle([sx, sy, sx + nw - 1, sy + nh - 1], radius=18,
                                             outline=(74, 84, 96), width=2)
    return sx, sy, nw, nh


def layout_vertical(canvas, W, H, spec, k=1.0):
    """竖版（1080x1920）：标题 → 证据图（模糊铺满，不留黑边）→ 要点沉底 → 来源

    ★[2026-10-15 重写] 修 vision 抽帧 4/10 的三个根因：
      ① 图区固定 0.46H 且近方形 ⇒ 宽扁截图被按高缩小、缩在中间、上下各空 400px
         ⇒ 图区改 0.20~0.34H 自适应，并用 paste_fill_blur 铺满（视觉上不再空）
      ② 要点从图下开始挤在上半屏，下半屏全空
         ⇒ 要点块**沉底对齐**（收在 0.80H），字号 52k、行距放宽，把下半屏用起来
      ③ src 由 render() 的 foot() 画在 H-0.175H，正好压在最后一条要点上
         （vision 抽帧实测「项目地址和一行命令装好重叠」）
         ⇒ src 改在本函数内**紧随要点之后**画；render() 对 vertical 不再重复 foot
    """
    d = ImageDraw.Draw(canvas)
    m = int(W * 0.07)
    cw = W - 2 * m
    # ★[2026-10-15] 内容底板：竖版 9:16 里横版素材天然占不满全高，纯黑大底会显得
    #   「上重下轻、中部空洞」（vision 抽帧 3/10）。加一块圆角底板把内容框成一张卡，
    #   视觉上就成了「有边框的版面」而不是「散落的元素 + 空黑」。
    d.rounded_rectangle([int(m * 0.55), int(H * 0.055), W - int(m * 0.55), int(H * 0.875)],
                        radius=int(W * 0.03), fill=(17, 22, 29), outline=(44, 51, 60), width=2)
    y = int(H * 0.105)
    tf = F(int(68 * k))
    for ln in wrap(str(spec.get("title") or ""), tf, cw, max_lines=2):
        d.text((m, y), ln, font=tf, fill=FG)
        y += int(tf.size * 1.24)
    # ★[2026-10-15] 副标题（一行中文）原来在竖版被丢掉，只在 bullets 为空时才用
    #   ⇒ 白扔一行信息、上部也更空。现在固定画在标题下。
    _sub = str(spec.get("sub") or "").strip()
    if _sub:
        y += int(H * 0.008)
        sf_ = F(int(40 * k))
        d.text((m, y), ellipsis(_sub, sf_, cw), font=sf_, fill=ACCENT)
        y += int(sf_.size * 1.30)
    y += int(H * 0.018)

    img_bottom = y
    img = spec.get("img")
    if img and os.path.exists(img):
        im = Image.open(img)
        # 图区高度：自然比例放大 1.5 倍，钳在 0.22H~0.34H。
        # ★[2026-10-15] 竖版高度预算：标题+副标题 ≈150px，要点块 ≈290~450px，
        #   烧入字幕占 0.78~0.87H（MarginV=0.13H，避开抖音底部 UI）⇒ 图区只能给
        #   0.22~0.34H，给多了要点就会被挤进字幕区。用 paste_fill_blur 把这块填满。
        nat = int(cw * im.height / max(1, im.width))
        ih = min(max(int(nat * 1.5) + int(H * 0.02), int(H * 0.22)), int(H * 0.34))
        paste_fill_blur(canvas, im, [m, y, W - m, y + ih])
        img_bottom = y + ih

    items = [str(x).strip() for x in (spec.get("bullets") or []) if str(x).strip()][:4]
    if not items and _sub:
        items = [_sub]
    src = str(spec.get("src") or "").strip()
    bullet_end = img_bottom
    if items:
        bf = F(int(58 * k))
        indent = int(58 * k)
        lh = int(bf.size * 1.30)
        gap = int(30 * k)
        block = sum(lh * len(wrap(it, bf, cw - indent, max_lines=2)) for it in items) \
            + gap * (len(items) - 1)
        # 要点块**收在 0.74H**：其下 0.78H 起是烧入字幕区（底板仍在，视觉是「字幕压在卡内」）
        yb = int(H * 0.74) - block
        if yb < img_bottom + int(H * 0.014):
            yb = img_bottom + int(H * 0.014)
        for it in items:
            for j, ln in enumerate(wrap(it, bf, cw - indent, max_lines=2)):
                d.text((m + indent, yb), ln, font=bf, fill=(202, 211, 220))
                if j == 0:      # 圆形项目符号（竖屏下比短横线更耐看）
                    d.ellipse([m + int(4 * k), yb + int(bf.size * 0.36),
                               m + int(24 * k), yb + int(bf.size * 0.64)], fill=ACCENT)
                yb += lh
            yb += gap
        bullet_end = yb - gap
    if src:
        sf = F(int(27 * k))
        # 0.77H 为上限：0.78H 起是烧入字幕区（MarginV=0.13H），不能压上去
        d.text((m, min(int(H * 0.77), bullet_end + int(H * 0.012))),
               ellipsis(src, sf, cw), font=sf, fill=(96, 138, 178))
    return canvas


def render(png, W, H, spec, brand=""):
    """按 spec 出一张幻灯片 PNG"""
    spec = dict(spec or {})
    canvas = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(canvas)
    # 极淡网格，增加科技质感
    step = 80
    for x in range(0, W, step):
        d.line([(x, 0), (x, H)], fill=(18, 22, 28), width=1)
    for y in range(0, H, step):
        d.line([(0, y), (W, y)], fill=(18, 22, 28), width=1)
    # 左侧强调条
    d.rectangle([0, 0, 10, int(H * 0.5)], fill=ACCENT)
    d.rectangle([0, int(H * 0.5), 10, H], fill=(30, 90, 150))

    k = 1.0
    img = spec.get("img")
    has_img = bool(img) and os.path.exists(img)
    lay = spec.get("layout")
    if not lay:
        if not has_img:
            lay = "text"
        elif H > W:
            lay = "vertical"
        else:
            im = Image.open(img)
            ar = im.width / max(1, im.height)
            lay = "full" if 1.55 <= ar <= 2.05 else "split"

    head(d, W, H, spec.get("tag"), brand, k)
    if lay == "text":
        layout_text(canvas, W, H, spec, k)
    elif lay == "split":
        layout_split(canvas, W, H, spec, k)
    elif lay == "vertical":
        layout_vertical(canvas, W, H, spec, k)
    else:
        layout_full(canvas, W, H, spec, k)
    # full/split/vertical 版式的 src 已在各自内部画出（2026-10-15）⇒ foot 不再重复，
    # 否则又会落回左下角、被底部烧入字幕盖住 / 压在要点上
    foot(d, W, H, None if lay in ("full", "split", "vertical") else spec.get("src"), k)
    canvas.save(png)
    return png


if __name__ == "__main__":
    # 自测：三版式各出一张
    out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/ns_selftest"
    os.makedirs(out, exist_ok=True)
    render(f"{out}/t_text.png", 1920, 1080,
           {"title": "本地跑大模型，一条命令搞定", "sub": "AI 资讯 · 每日精选", "tag": "AI 资讯"}, "江南烟雨红楼")
    render(f"{out}/t_full.png", 1920, 1080,
           {"title": "ollama/ollama", "sub": "181,120 ★ · Go",
            "img": sys.argv[2] if len(sys.argv) > 2 else None,
            "src": "数据来源 GitHub API", "tag": "GitHub 热门"}, "江南烟雨红楼")
    render(f"{out}/t_vert.png", 1080, 1920,
           {"title": "本地跑大模型", "bullets": ["一条命令装好", "离线可用", "支持多模型"],
            "img": sys.argv[2] if len(sys.argv) > 2 else None,
            "src": "数据来源 GitHub API", "tag": "GitHub 热门"}, "江南烟雨红楼")
    print("自测产物:", out)