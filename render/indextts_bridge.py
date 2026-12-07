#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""indextts_bridge.py —— IndexTTS-2.5 批量配音桥（Modal A100）

设计要点（为什么这么接）：
  make_video_v3.py 的配音是「逐句 _tts_save → 缓存到 c_<sha1>.mp3 → 主循环查缓存」。
  IndexTTS 走 Modal，一次冷启动就要 3-4 分钟，**逐句调等于灾难**。
  所以这里做「一次调用、批量合成」：把整篇所有句子一次性送上 A100，
  回来后在本地转成 mp3，写到与 edge 完全相同的缓存路径。
  ⇒ make_video_v3 主循环无需改动，缓存命中即用；失败自动回退 edge。

用法：
    from indextts_bridge import batch_synth
    mapping = batch_synth(["第一句。", "第二句。"])   # -> {text: local_mp3_path}

环境变量：
    VOICE_TTS_ENGINE=indextts  让 make_video_v3 启用本桥
    MODAL_GPU=A100-40GB
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

ROOT = "/opt/data"
VENV_PY = f"{ROOT}/.venv/bin/python3"
MODAL = f"{ROOT}/.venv/bin/modal"
SCRIPT = f"{ROOT}/scripts/modal_tts_indextts.py"
SCRATCH = f"{ROOT}/cache/scratch/duanju/tts"     # main() 把 wav 取回到这里
PROXY = os.environ.get("VOICE_PROXY", "http://127.0.0.1:7890")
FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"


def _log(obj):
    try:
        line = json.dumps({"t": time.strftime("%F %T"), **obj}, ensure_ascii=False)
        with open(f"{ROOT}/logs/indextts_bridge.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def cache_key(text: str) -> str:
    """与 make_video_v3._tts_cache_key 保持一致的命名空间，但加 itts 前缀防混用。"""
    # ★2026-12-06：缓存键必须带「引擎 + 语速 + 参考音」指纹。
    #   原来只哈希 text ⇒ 用户把 VOICE_SPEED 从 1.5 改成 1.75 后，
    #   原来 1.5× 的缓存会被直接命中，成片里同一支片混着两种语速，且查不出来。
    speed = os.environ.get("VOICE_SPEED", "1.75")
    ref = os.environ.get("VOICE_REF", "out/ref/ref.wav")
    fp = f"itts|{speed}|{ref}|{text}"
    return "itts_" + hashlib.sha1(fp.encode("utf-8")).hexdigest()[:16] + ".mp3"


def _atempo_chain(speed: float) -> str:
    """把任意倍速拆成多级 ≤1.5 的 atempo（单级大倍率会有金属感）。

    ★2026-12-06 用户定档：默认 1.5×（克隆音色 + 后期变速，音高不变）。
    拆级实测：1.65× = 1.5×1.1；1.75× = 1.4×1.25；>2.0 也按同样规则继续拆。
    """
    if speed <= 0:
        return ""
    parts = []
    rest = speed
    while rest > 1.5:
        parts.append("atempo=1.5")
        rest /= 1.5
    if abs(rest - 1.0) > 0.001:
        parts.append(f"atempo={rest:.4f}")
    return ",".join(parts)


def _to_mp3(wav: str, dst: str) -> bool:
    """22050Hz 单声道 wav → 44100Hz 单声道 mp3。统一采样率，避免拼接时音色跳变。

    ★2026-12-06：加 VOICE_SPEED（默认 1.5）——克隆出来的原声约 2.8-3.3 字/秒（念经节奏），
    用户拍定 1.5× 作为默认口播语速（4.3-4.9 字/秒，正好落在口播标准区间）。
    用 atempo 时间伸缩：音高与音色不变，只压缩时长；级联拆分避免单级大倍率的金属感。
    """
    try:
        try:
            speed = float(os.environ.get("VOICE_SPEED", "1.5"))
        except Exception:                                    # noqa: BLE001
            speed = 1.5
        af = _atempo_chain(speed)
        cmd = [FFMPEG, "-v", "error", "-y", "-i", wav]
        if af:
            cmd += ["-af", af]
        cmd += ["-ar", "44100", "-ac", "1", "-b:a", "128k", dst]
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        return os.path.exists(dst) and os.path.getsize(dst) > 4000 and r.returncode == 0
    except Exception as e:
        _log({"kind": "ffmpeg_fail", "err": str(e)[:150]})
        return False


def _alert(msg: str) -> None:
    """音色降级/云端全挂时的强提醒——绝不静默换成别人的声音。"""
    try:
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "qq_ack.py"), "-"],
                       input=msg, text=True, timeout=60)
    except Exception:                                        # noqa: BLE001
        pass
    _log({"kind": "alert", "msg": msg[:200]})


def _ms_synth(texts, tag, out_dir, timeout=None):
    """魔搭免费实例（CPU）跑同一个 IndexTTS-2.5 —— 不在 Modal 这条船上，音色与主力一致。"""
    if not texts:
        return {}
    ref = os.path.join(ROOT, "cache/scratch/voiceref/ref.wav")
    if not os.path.exists(ref):
        _log({"kind": "ms_no_ref", "ref": ref})
        return {}
    env = {k: v for k, v in os.environ.items() if k not in ("https_proxy", "HTTPS_PROXY")}
    env["NO_PROXY"] = "127.0.0.1,localhost"
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "modelscope_tts.py"),
             "synth", ref, json.dumps(texts, ensure_ascii=False), tag,
             out_dir],
            capture_output=True, text=True, cwd=ROOT,
            timeout=timeout or int(os.environ.get("MS_TTS_TIMEOUT", "2400")), env=env)
    except Exception as e:                                   # noqa: BLE001
        _log({"kind": "ms_exc", "err": str(e)[:200]})
        return {}
    if r.returncode != 0:
        _log({"kind": "ms_fail", "rc": r.returncode, "tail": ((r.stdout or "") + (r.stderr or ""))[-500:]})
        return {}
    out = {}
    for i, t in enumerate(texts):
        wav = os.path.join(out_dir, f"{tag}_{i:02d}.wav")
        if os.path.exists(wav):
            dst = os.path.join(out_dir, cache_key(t))
            if _to_mp3(wav, dst):
                out[t] = dst
    _log({"kind": "ms_done", "requested": len(texts), "ok": len(out)})
    print(f"[indextts] 魔搭 CPU 合成 {len(out)}/{len(texts)} 句", flush=True)
    return out


def batch_synth(texts, tag=None, timeout=3000, out_dir=None):
    """一次 Modal 调用合成全部句子。

    返回 {原文: 本地 mp3 路径}，只包含成功的句子；失败的句子调用方回退 edge。
    """
    texts = [t.strip() for t in (texts or []) if t and t.strip()]
    if not texts:
        return {}
    tag = tag or f"mv3_{int(time.time())}"
    out_dir = out_dir or SCRATCH
    os.makedirs(out_dir, exist_ok=True)

    t0 = time.time()
    env = dict(
        os.environ,
        LINES=json.dumps(texts, ensure_ascii=False),
        TAG=tag,
        MODAL_GPU=os.environ.get("MODAL_GPU", "A100-40GB"),
        https_proxy=PROXY,
        HTTPS_PROXY=PROXY,
    )
    # ★2026-12-06：缓存优先 + 魔搭兜底 + 切音色告警（用户要求：Modal 不在线也要有本人的声音）
    # ① 缓存优先：同一句（引擎+语速+参考音指纹相同）直接复用，既不烧算力也不等云
    cached = {}
    for t in texts:
        p = os.path.join(out_dir, cache_key(t))
        if os.path.exists(p) and os.path.getsize(p) > 4000:
            cached[t] = p
    todo = [t for t in texts if t not in cached]
    if not todo:
        _log({"kind": "cache_hit_all", "n": len(texts)})
        return cached
    if cached:
        _log({"kind": "cache_partial", "hit": len(cached), "todo": len(todo)})
        texts_orig, texts = texts, todo

    _log({"kind": "batch_start", "n": len(texts), "tag": tag})

    try:
        r = subprocess.run(
            [MODAL, "run", SCRIPT],
            env=env, capture_output=True, text=True, timeout=timeout,
            cwd=ROOT)
    except subprocess.TimeoutExpired:
        _log({"kind": "batch_timeout", "n": len(texts), "timeout": timeout})
        return cached | _ms_synth(texts, tag, out_dir)
    except Exception as e:
        _log({"kind": "batch_exc", "err": str(e)[:200]})
        return cached | _ms_synth(texts, tag, out_dir)

    # ★[2026-12-05 修日志盲区] 原来只记 rc、不记 stderr ⇒ 实测 17:34 那次
    #   「64 句全部失败、elapsed=2.5s、rc=1」，日志里查不到任何原因，
    #   只能靠手动重跑去猜。现在把 ±800 字符 stderr 落盘，并做一次自动重试
    #   （Modal 冷启动/调度抖动时 rc=1 是瞬时的，重试基本能救回来）。
    if r.returncode != 0:
        _log({"kind": "batch_fail", "n": len(texts), "rc": r.returncode,
              "elapsed": round(time.time() - t0, 1),
              "stderr": (r.stderr or "")[-800:],
              "stdout": (r.stdout or "")[-300:]})
        print(f"[indextts] modal rc={r.returncode}，重试一次…", flush=True)
        try:
            r = subprocess.run([MODAL, "run", SCRIPT], env=env,
                               capture_output=True, text=True,
                               timeout=timeout, cwd=ROOT)
        except Exception as e:                                 # noqa: BLE001
            _log({"kind": "batch_exc2", "err": str(e)[:200]})
            return {}
        if r.returncode != 0:
            _log({"kind": "batch_fail2", "rc": r.returncode,
                  "stderr": (r.stderr or "")[-800:]})
            return cached | _ms_synth(texts, tag, out_dir)

    stdout = (r.stdout or "") + (r.stderr or "")
    # main() 的返回形如：结果 [(0, True), (1, True)] → /opt/data/cache/scratch/duanju/tts
    ok_idx = []
    for ln in stdout.splitlines():
        if ln.startswith("结果 [") or "结果 [" in ln:
            try:
                seg = ln[ln.index("结果 ") + 3:]
                arr = json.loads(seg[:seg.rindex("]") + 1])
                ok_idx = [i for i, ok in arr if ok]
            except Exception:
                pass

    mapping = {}
    for i, text in enumerate(texts):
        if ok_idx and i not in ok_idx:
            continue
        wav = os.path.join(out_dir, f"{tag}_{i:02d}.wav")
        if not os.path.exists(wav):
            # 没有 index 信息时，退一步：按文件存在性判断
            if i not in ok_idx:
                continue
        dst = os.path.join(out_dir, cache_key(text))
        if _to_mp3(wav, dst):
            mapping[text] = dst

    dur = round(time.time() - t0, 1)
    _log({"kind": "batch_done", "requested": len(texts), "ok": len(mapping),
          "elapsed": dur, "rc": r.returncode})
    print(f"[indextts] 批量合成 {len(mapping)}/{len(texts)} 句，耗时 {dur}s", flush=True)
    if len(mapping) < len(texts):
        missing = [t for t in texts if t not in mapping]
        print(f"[indextts] Modal 未出：{len(missing)} 句，转魔搭 CPU…", flush=True)
        mapping.update(_ms_synth(missing, tag, out_dir))
        still = [t for t in texts if t not in mapping]
        if still:
            # 不许静默变声：走到这里说明 Modal 与魔搭都不可用，剩下的只能 edge-tts（不是本人音色）
            _alert(f"⚠️ 音色降级：{len(still)}/{len(texts)} 句 Modal 与魔搭都不可用，本次成片这些句子"
                   f"会用 edge-tts 合成的声音（非本人音色）。语音引擎需检查。")
            _log({"kind": "voice_degraded", "n": len(still)})
    return (cached | mapping) if cached else mapping


if __name__ == "__main__":
    lines = sys.argv[1:]
    if not lines:
        lines = ["这是一次索引语音合成测试。", "第二句用来确认批量接口正常。"]
    m = batch_synth(lines)
    for k, v in m.items():
        print(f"  {k[:22]} -> {v}")
    print(f"合计 {len(m)}/{len(lines)}")
