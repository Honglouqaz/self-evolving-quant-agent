#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""audit_subs.py —— 字幕审查（放在 ASS 生成之后、ffmpeg 烧录之前）

【为什么必须在烧录前查】
字幕是 libass **烧进画面**的，一旦成片就改不动了：
  · 在 ASS 阶段改：改文本/时间轴/边距，成本 ≈ 0（不用重渲任何一帧）
  · 在成片阶段查：只能抽帧看外观，发现问题就得重渲全部 100 个分片（20 分钟）
所以字幕的主检查点放在「write_ass() 之后、concat/烧录之前」。

【查什么】（按危害排序）
1. 时间轴重叠     —— 两条字幕同时出现 ⇒ 画面叠字，必重渲才能救
2. 空字幕/纯标点  —— 闪一下空白，观众以为卡了
3. 单条过短       <0.5s 中文 4 字以上读不完（闪现）
4. 单条过长       >9s 一条字幕不动，像忘了切
5. 字数溢出       横版一行 >24 字 / 竖版一行 >14 字 ⇒ 出画或压边
6. 边距过小       MarginL/R < 画面宽 3% ⇒ 手机端会被圆角/黑边吃掉
7. 时间轴越界     end 超过成片时长 ⇒ 最后一句永远不消失
8. 字体不可用     libass 找不到字体会烧成方块（本机曾整链断裂）

用法:
  python3 scripts/audit_subs.py <subs.ass> [--size 1920x1080] [--dur 216.7] [--strict]
  退出码：0 通过 / 1 有硬问题 / 2 文件不存在
"""
import argparse
import os
import re
import sys

OK, BAD, WARN, INFO = "✅", "❌", "⚠️ ", "ℹ️ "


def parse_ass(path):
    """返回 (header_lines, [(start, end, text, raw)], style_info)"""
    head, events = [], []
    cur_style = {}
    in_events = False
    for ln in open(path, encoding="utf-8", errors="ignore"):
        s = ln.rstrip("\n")
        if s.startswith("[") and s.endswith("]"):
            in_events = s.strip().lower() == "[events]"
            head.append(s)
            continue
        if not in_events:
            if s.lower().startswith("style:"):
                f = s.split(":", 1)[1].split(",")
                if len(f) > 15:
                    cur_style[f[0].strip()] = {
                        "font": f[1].strip(), "size": f[2].strip(),
                        "ml": f[19].strip() if len(f) > 19 else "",
                        "mr": f[20].strip() if len(f) > 20 else "",
                        "mv": f[21].strip() if len(f) > 21 else "",
                    }
            head.append(s)
            continue
        if not s.lower().startswith("dialogue:"):
            continue
        body = s.split(":", 1)[1]
        parts = body.split(",", 9)
        if len(parts) < 10:
            continue
        try:
            st = to_sec(parts[1])
            en = to_sec(parts[2])
        except Exception:                                   # noqa: BLE001
            continue
        text = parts[9]
        # ★[2026-12-08] 跳过 ASS 矢量绘图行。字幕文件里除了文字，还有用 Dialogue 承载的
        #   绘图指令（例如分隔线「m 0 0 l 1920 0 1920 -10 0 -10」）。这类行常常挂在
        #   0→整片时长上，会被当成「和每条字幕都重叠」⇒ 报「真叠字 1 处」的假警报。
        #   判据：去掉 override tag 后，整条以 m/l/b/s/p/c 等 path 命令开头且不含中文。
        _plain = re.sub(r"\{[^}]*\}", "", text).strip()
        if re.match(r"^[mlbspc]\s+[-\d.]", _plain) and not re.search(r"[\u4e00-\u9fff]", _plain):
            continue
        events.append((st, en, text, s))
    return head, events, cur_style


def to_sec(t):
    t = t.strip()
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def clean(text):
    """去掉 ASS override tag 与换行标记，得到观众真正看到的字。"""
    t = re.sub(r"\{[^}]*\}", "", text)
    t = t.replace("\\N", "\n").replace("\\n", "\n")
    return t.strip()


def han_len(t):
    return len(re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", t.replace("\n", "")))


def _parse_ts(s):
    h, m, rest = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(rest)


def _fmt_ts(t):
    t = max(0.0, t)
    h = int(t // 3600); m = int((t % 3600) // 60); s = t - h * 3600 - m * 60
    return f"{h}:{m:02d}:{s:05.2f}"


def auto_fix_overlaps(ass_path, W=1920, H=1080, min_dur=0.5, gap=0.05, max_rounds=6):
    """把真叠字的字幕条改好。返回 (截短处数, 合并处数)。

    判据：两条字幕时间重叠 > SUB_OVERLAP_TOL（默认 0.35s）算真叠字；
    正常过渡重叠（设计值 0.29-0.30s，防硬切）不碰。

    两种修法：
      ① 前一条结束时间提前到后一条开始前 gap 秒 —— 常规情况
      ② 若因此前一条不足 min_dur（0.5s，只闪一下），说明这两句本该是一条
         ⇒ 文本用「，」连起来合并成一条，时间取两段并集

    ★ 必须**多轮反复扫描**：真叠字会连成串（A-B 修好后 B 的起点又和 C 撞），
      单趟过一遍实测剩 2 处没修掉。最多 max_rounds 轮，某轮零改动即停。
    """
    tol = float(os.environ.get("SUB_OVERLAP_TOL", "0.35"))
    lines = open(ass_path, encoding="utf-8").read().split("\n")
    fixed = merged = 0

    for _round in range(max_rounds):
        # 按开始时间排序再动手，避免「文件顺序 ≠ 时间顺序」导致修出错乱时间轴
        idx = [i for i, l in enumerate(lines) if l.startswith("Dialogue:")]
        idx.sort(key=lambda k: _parse_ts(lines[k].split(",", 3)[1]))
        if len(idx) < 2:
            break
        changed = 0
        i = 0
        while i < len(idx) - 1:
            a_line, b_line = lines[idx[i]], lines[idx[i + 1]]
            fa, fb = a_line.split(",", 9), b_line.split(",", 9)
            if len(fa) < 10 or len(fb) < 10:
                i += 1
                continue
            a_start, a_end = _parse_ts(fa[1]), _parse_ts(fa[2])
            b_start, b_end = _parse_ts(fb[1]), _parse_ts(fb[2])
            if a_end - b_start <= tol:          # 正常过渡，不动
                i += 1
                continue
            new_end = b_start - gap
            if new_end - a_start < min_dur:
                # 太短 ⇒ 合并成一条
                # ★★★[2026-12-08 修「合并后时间倒挂」] 原来直接 fa[2] = fb[2]，
                #   一旦两行的**文件顺序和时间顺序不一致**，就会写出 end < start 的
                #   畸形字幕（实测出现 12.77→11.60），观众看到的是这条永远不显示、
                #   下一条提前出现，还连带报出「真叠字 2 处」的假警报。
                #   结束时间必须取两段的 max，时间顺序天然正确。
                fa[2] = _fmt_ts(max(a_end, b_end))
                # 文本拼接去重复标点（原来会拼出「12月6号，，普林斯顿」这种双逗号）
                _t1 = fa[9].rstrip("}，,、 。")
                _t2 = fb[9].lstrip("{，,、 ")
                fa[9] = _t1 + "，" + _t2
                lines[idx[i]] = ",".join(fa)
                lines[idx[i + 1]] = ""
                # 清掉空行，重建索引继续
                lines[:] = [l for l in lines if l != ""]
                idx = [k for k, l in enumerate(lines) if l.startswith("Dialogue:")]
                merged += 1
                changed += 1
                continue                       # 当前位置重扫
            fa[2] = _fmt_ts(new_end)
            lines[idx[i]] = ",".join(fa)
            fixed += 1
            changed += 1
            i += 1
        if changed == 0:
            break

    open(ass_path, "w", encoding="utf-8").write("\n".join(l for l in lines if l != ""))
    return fixed, merged


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ass")
    ap.add_argument("--size", default="1920x1080")
    ap.add_argument("--dur", type=float, default=0.0, help="成片时长，用于越界检查")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--font-dir", default="/opt/data/fonts")
    a = ap.parse_args()

    if not os.path.exists(a.ass):
        print(f"{BAD} ASS 不存在：{a.ass}")
        return 2

    W, H = (int(x) for x in a.size.lower().split("x"))
    portrait = H > W
    head, events, styles = parse_ass(a.ass)

    fails, warns, rows = [], [], []

    def add(item, ok, detail, fix="", hard=True):
        st = OK if ok else (BAD if hard else WARN)
        rows.append((item, st, detail))
        if not ok:
            (fails if hard else warns).append((item, detail, fix))

    add("字幕条数", len(events) > 0, f"{len(events)} 条",
        "字幕为空 ⇒ 检查 --subs 是否开启、write_ass 是否被执行")

    if events:
        events.sort(key=lambda x: x[0])

        # 1) 时间轴重叠
        #    ★[2026-12-08] 必须留过渡容差。实测成片里每条字幕故意比下一条早结束 0.29-0.30s
        #      （write_ass 里就是交错 0.3s），目的是避免字幕硬切。按 0.02s 判定会把
        #      一条完全正常的片子判成「41 处叠字」——误报比漏报更伤，会让人不再信任检查。
        #      只有重叠 > 0.35s 才是真叠字（前一句压在后一句上，观众看到两行）。
        OVERLAP_TOL = float(os.environ.get("SUB_OVERLAP_TOL", "0.35"))
        # ★[2026-12-08] 必须按**开始时间排序**再比较相邻两条。
        #   ASS 文件里 Dialogue 的书写顺序不保证等于时间顺序（尤其合并/重排之后），
        #   按文件顺序比 events[i-1] 会拿错对象，既漏报真叠字也误报假叠字。
        _ev_sorted = sorted(events, key=lambda e: e[0])
        overlap = []
        for i in range(1, len(_ev_sorted)):
            if _ev_sorted[i][0] < _ev_sorted[i - 1][1] - OVERLAP_TOL:
                overlap.append((_ev_sorted[i - 1][1], _ev_sorted[i][0], i))
        add("时间轴真叠字", not overlap, f"{len(overlap)} 处（过渡重叠≤{OVERLAP_TOL}s 不计）",
            "前一句压在后一句上会显示两行；改 ASS 时间轴即可，不重渲素材",
            hard=True)

        # 2) 空/纯标点
        empty = [e for e in events if han_len(clean(e[2])) == 0]
        add("空字幕", not empty, f"{len(empty)} 条",
            "空字幕会闪一下空白，像卡住了；删掉或并入相邻条", hard=True)

        # 3) 过短
        short = [(e[0], e[1], clean(e[2])) for e in events
                 if (e[1] - e[0]) < 0.5 and han_len(clean(e[2])) >= 4]
        add("单条过短(<0.5s)", not short, f"{len(short)} 条",
            "闪现观众读不完；与相邻条合并而不是重做", hard=False)

        # 4) 过长
        long_ = [(e[0], e[1] - e[0], clean(e[2])[:16]) for e in events if (e[1] - e[0]) > 9]
        add("单条过长(>9s)", not long_, f"{len(long_)} 条",
            "一条字幕停太久像忘了切；拆成两条", hard=False)

        # 5) 字数溢出
        lim = 14 if portrait else 24
        over = [(e[0], clean(e[2]), han_len(clean(e[2]))) for e in events
                if max((han_len(x) for x in clean(e[2]).split("\n")), default=0) > lim]
        add(f"单行字数(>{lim})", not over, f"{len(over)} 条",
            "会出画或压到边缘；在写 ASS 时按词边界加 \\N 换行（已有 split 逻辑，检查是否生效）",
            hard=False)

        # 6) 时间轴越界
        last_end = max(e[1] for e in events)
        if a.dur > 0:
            add("末条越界", last_end <= a.dur + 0.5,
                f"末条结束 {last_end:.1f}s / 成片 {a.dur:.1f}s",
                "末条超过成片时长会导致字幕永不消失", hard=True)
        else:
            add("末条结束", True, f"{last_end:.1f}s（未给 --dur，跳过越界检查）", "", hard=False)

    # 7) 边距
    if styles:
        st0 = list(styles.values())[0]
        try:
            ml, mr = int(st0.get("ml") or 0), int(st0.get("mr") or 0)
            min_m = max(10, int(W * 0.03))
            add("左右边距", ml >= min_m and mr >= min_m,
                f"L={ml} R={mr}（建议≥{min_m}，画面宽 {W}）",
                "手机端圆角/黑边会吃掉贴边字幕；改 Style 行即可，零渲染成本",
                hard=False)
        except Exception:                                   # noqa: BLE001
            pass

        # 8) 字体可用性
        fonts = set()
        for v in styles.values():
            if v.get("font"):
                fonts.add(v["font"].strip("@"))
        missing = []
        avail = set()
        for d in (a.font_dir, "/usr/share/fonts", "/opt/data/fonts"):
            if os.path.isdir(d):
                for root, _dirs, files in os.walk(d):
                    for f in files:
                        if f.lower().endswith((".ttf", ".otf", ".ttc")):
                            avail.add(os.path.splitext(f)[0].lower())
        # ★ 字体白名单：这些是 Ubuntu/Debian 及 GHA runner 自带的 CJK 字体。
        #   NAS 容器里没装不代表渲染机上没有（v10 就是在 GHA 上烧的，画面中文正常）。
        #   不设白名单会在 NAS 上跑审查时把每条片子都误报「字体缺失」。
        COMMON_CJK = {
            "wenquanyizenhei", "wenquanyimicrohei", "notosanscjk", "notosanssc",
            "notoserifcjk", "sourcehansans", "sourcehanserif", "droidsansfallback",
            "arphicuming", "arphicukai", "uming", "ukai", "lxgwwenkai", "lxgwwenkailite",
            "microsoftyahei", "simhei", "simsun", "pingfangsc", "heitisc",
        }
        for f in fonts:
            key = re.sub(r"[\s\-_]", "", f).lower()
            if any(key in re.sub(r"[\s\-_]", "", x).lower() for x in avail):
                continue
            if any(key.startswith(c) or c in key for c in COMMON_CJK):
                continue                     # 系统通用 CJK 字体，视为可用
            missing.append(f)
        add("字体可用", not missing, f"{','.join(fonts) or '-'}"
            + (f"（缺 {','.join(missing)}）" if missing else ""),
            "libass 找不到字体会烧成方块（本机曾因此整链断裂）", hard=True)

    # 输出
    print("=" * 66)
    print(f"字幕审查  {os.path.basename(a.ass)}  [{a.size}]{' 竖版' if portrait else ''}")
    print("=" * 66)
    for item, st, detail in rows:
        print(f"{st} {item:<16s} {detail}")
    if fails:
        print("-" * 66)
        print("硬问题（必须修；改 ASS 后只重渲分片，素材不用重做）：")
        for item, detail, fix in fails:
            print(f"  · {item}: {detail}")
            if fix:
                print(f"    → {fix}")
    if warns:
        print("-" * 66)
        print("提示：")
        for item, detail, fix in warns:
            print(f"  · {item}: {detail}" + (f"\n    → {fix}" if fix else ""))
    if not fails and not warns:
        print("-" * 66)
        print("字幕全部通过")
    return 1 if fails or (a.strict and warns) else 0


if __name__ == "__main__":
    sys.exit(main())
