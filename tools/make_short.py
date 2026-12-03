#!/usr/bin/env python3
"""라이프글로우 쇼츠 한 편을 스펙(JSON)대로 렌더링한다.

레이아웃 (720x1280 좌표 기준, 30fps; 출력은 기본 1080x1920 고화질, --res 720 이면 720x1280):
  - 상단 2줄 제목 고정 (1줄 노랑 / 2줄 흰색, 강조 키워드 하늘색)
  - 가운데 원본 클립 720x774 (y=273), 문장마다 1~2컷
  - 클립 아래쪽에 1~3어절 자막 (흰 글씨 + 검은 외곽선), 포인트 그래픽(칩·큰 라벨)
  - 내레이션 구간(TTS)과 원본 발언 구간(type: original, 원본 소리 + 노란 자막)을 번갈아 배치, BGM은 mix_audio.py로 덕킹

TTS 폴더(tools/typecast_tts.py 결과: 01.wav, 01.json …)가 있으면 문장 길이와 자막 타이밍을
그 음성에 맞춘다. 없으면 글자 수로 길이를 추정해 무음 미리보기를 만든다.

사용 예:
  python3 tools/make_short.py shorts/ep01_baejongok.json --tts out/ep01/tts --out ep01.mp4
  python3 tools/make_short.py shorts/ep01_baejongok.json --out preview.mp4   # 무음 미리보기
"""

import argparse
import shutil
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

W, H, FPS = 720, 1280, 30
# 레이아웃 좌표는 720x1280 기준 그대로 두고, 마지막에 1.5배(1080x1920)로 키워 고화질로 내보낸다 (2026-11-04 이호준).
# 자막(ASS)과 제목 띠는 1080 해상도에서 직접 그려 글자가 선명하다. --res 720 이면 예전처럼 720x1280.
OUT_SCALE = 1.5
# 고화질 인코딩: 1080x1920 30fps 기준 평균 약 10~12Mbps (45~60초 쇼츠 ≈ 50~100MB).
# 원본 클립이 대개 720p 이하라 CRF만 쓰면 4Mbps 남짓에 그쳐, 평균 비트레이트를 10Mbps로 정해 준다.
VIDEO_ENC = ["-c:v", "libx264", "-preset", "slow", "-b:v", "10M", "-maxrate", "14M", "-bufsize", "20M",
             "-profile:v", "high", "-level", "4.2", "-g", "60", "-pix_fmt", "yuv420p", "-color_range", "tv",
             "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
# 기존 채널 영상(차승원·박미선 편) 실측: 영상 720x774 @ y=273, 제목 1줄 y≈147, 2줄 y≈233, 자막 y≈770
VIDEO_Y, VIDEO_H = 273, 774
TITLE_SIZE, TITLE_Y1, TITLE_Y2 = 68, 147, 233
CAPTION_Y = 770
# 사진·정지 화면 확대(zoompan)는 위치가 정수 픽셀로 반올림돼 떨려 보이므로 SS배 해상도에서 계산하고 줄인다
SS = 4
FONT_DIR = os.environ.get("LIFEGLOW_FONTS", "/mnt/project-files/assets/fonts/paperlogy")
FONT = "Paperlogy 8 ExtraBold"
TOOLS = Path(__file__).resolve().parent
# 효과음 (ElevenLabs sound-generation으로 한 번 만들어 공유 폴더에 둠, 공개 저장소에는 올리지 않음)
SFX_DIR = Path(os.environ.get("LIFEGLOW_SFX", "/mnt/project-files/assets/sfx"))
# 효과음별 음량(dB, 파일 피크 -1 dBFS 기준)과 소리의 정점까지 걸리는 시간(초).
# 우쉬는 정점이 컷에 맞도록 앞당겨 튼다.
SFX = {"pop": (-6, 0.0), "whoosh": (-8, 0.1), "ding": (-5, 0.0)}

YELLOW, WHITE, CYAN, BLACK = "FCF103", "FFFFFF", "00FEFD", "000000"  # 기존 채널 영상 실측 색


def ass_color(rgb, alpha="00"):
    r, g, b = rgb[0:2], rgb[2:4], rgb[4:6]
    return f"&H{alpha}{b}{g}{r}".upper()


def ass_time(t):
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02}:{s:02}.{cs:02}"


def duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json",
                          str(path)], capture_output=True, text=True, check=True)
    return float(json.loads(out.stdout)["format"]["duration"])


def estimate_words(text, rate):
    """TTS가 없을 때: 어절별 길이를 글자 수 비례로 나눈 가짜 타임스탬프."""
    words = text.split()
    weights = [max(len(re.sub(r"[^\w]", "", w)), 1) for w in words]
    total = sum(weights) / rate
    t, out = 0.0, []
    for w, n in zip(words, weights):
        d = n / rate
        out.append({"text": w, "start": t, "end": t + d})
        t += d
    return out, total + 0.25


def words_from_audio(text, wav, dur):
    """타임스탬프 없는 TTS 파일: 쉼표 위치를 음성 속 쉼(무음)에 맞추고, 구간 안에서는 글자 수 비례."""
    phrases = [ph.strip() for ph in re.split(r"(?<=,)\s+", text) if ph.strip()]
    out = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(wav), "-af", "silencedetect=n=-40dB:d=0.1",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    starts = [float(x) for x in re.findall(r"silence_start: ([0-9.]+)", out)]
    ends = [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", out)]
    pauses = [(a, b) for a, b in zip(starts, ends) if 0.05 < a and b < dur - 0.05]
    pauses = sorted(sorted(pauses, key=lambda p: p[0] - p[1])[:len(phrases) - 1])
    if len(pauses) != len(phrases) - 1:
        pauses, phrases = [], [text]
    bounds = [0.0] + [x for p in pauses for x in p] + [dur]
    words = []
    for k, ph in enumerate(phrases):
        a, b = bounds[2 * k], bounds[2 * k + 1]
        ws, _ = estimate_words(ph, 1.0)
        span = ws[-1]["end"] or 1.0
        words += [{"text": w["text"], "start": a + w["start"] / span * (b - a),
                   "end": a + w["end"] / span * (b - a)} for w in ws]
    return words


def extract_original(src, parts, out, lufs=-16):
    """원본 영상의 발언 구간들을 잘라 이어 붙이고 내레이션과 비슷한 크기로 맞춘다.
    src 는 경로 또는 파트 → 경로 함수 (파트마다 다른 원본 영상을 쓸 때)."""
    ins, filt = [], []
    for i, p in enumerate(parts):
        d = p["end"] - p["start"]
        ins += ["-ss", f"{p['start']:.3f}", "-t", f"{d:.3f}", "-i", src(p) if callable(src) else src]
        # 이어지는 구간(앞 구간 끝 = 이 구간 시작, 화면 위치만 바꾼 경우)은 페이드 없이 붙인다
        fin = "" if i > 0 and abs(parts[i - 1]["end"] - p["start"]) < 0.01 else "afade=t=in:d=0.03,"
        fout = ("" if i + 1 < len(parts) and abs(parts[i + 1]["start"] - p["end"]) < 0.01
                else f"afade=t=out:st={max(d - 0.04, 0):.3f}:d=0.04,")
        filt.append(f"[{i}:a]aformat=sample_rates=48000:channel_layouts=mono,{fin}{fout}anull[p{i}]")
    filt.append("".join(f"[p{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1,"
                f"loudnorm=I={lufs}:TP=-2:LRA=11,aresample=48000")
    subprocess.run(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(filt), str(out)],
                   check=True)


def scene_cuts(src, until, threshold=4.0):
    """원본 영상의 장면 전환 시각(초) 목록."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-t", f"{until:.2f}", "-i", src, "-an", "-vf",
                          f"scale=480:-2,scdet=threshold={threshold}", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    return [float(x) for x in re.findall(r"lavfi\.scd\.time: ([0-9.]+)", out)]


def avoid_slivers(start, dur, cuts, min_shot=0.5):
    """클립 앞뒤에 min_shot초보다 짧은 장면 조각이 걸리면 그 조각 대신 이웃 장면의 첫/끝 프레임을 늘린다.
    화면만 바뀌고 길이는 그대로라 원본 발언 구간의 소리 싱크가 유지된다. → (영상 시작, 앞 패딩, 영상 길이)"""
    inner = [c for c in cuts if start < c < start + dur]
    vs, ve = start, start + dur
    if inner and inner[0] - start < min_shot:
        vs = inner[0]
    if inner and start + dur - inner[-1] < min_shot and inner[-1] > vs:
        ve = inner[-1]
    return vs, vs - start, max(ve - vs, 0.04)


def face_track(src, start, end, step=0.25, xrange=None):
    """클립 구간에서 0.25초마다 가장 큰 얼굴의 가로 중심(원본 픽셀)을 찾아 [(초, x)] 로 돌려준다.
    튀는 값은 중앙값 필터로 거르고 이동 평균으로 부드럽게 만든다 (카메라가 천천히 따라가는 느낌)."""
    import cv2
    import numpy as np
    src_w = int(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width", "-of", "csv=p=0", src], capture_output=True, text=True).stdout)
    casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    prof = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
    ts, xs = [], []
    k = 0
    while start + k * step <= end + 1e-6:
        t = start + k * step
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", src, "-frames:v", "1",
                              "-vf", "scale=960:540", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                             capture_output=True).stdout
        if len(raw) == 960 * 540:
            g = np.frombuffer(raw, np.uint8).reshape(540, 960)
            # 완성본 검사(qc_short.py 인물 중심)와 같은 기준: 정면 + 옆얼굴(좌우) 중 가장 큰 얼굴
            faces = list(casc.detectMultiScale(g, 1.1, 5, minSize=(50, 50)))
            faces += list(prof.detectMultiScale(g, 1.1, 5, minSize=(50, 50)))
            faces += [(960 - x - w, y, w, h) for x, y, w, h in
                      prof.detectMultiScale(g[:, ::-1].copy(), 1.1, 5, minSize=(50, 50))]
            if xrange:
                # 두 사람이 나오는 컷: 말하는 사람이 있는 가로 범위(원본 픽셀)의 얼굴만 따라간다
                faces = [f for f in faces if xrange[0] <= (f[0] + f[2] / 2) * src_w / 960 <= xrange[1]]
            if len(faces):
                x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
                ts.append(t - start)
                xs.append((x + w / 2) * src_w / 960)
        k += 1
    if not xs:
        return [(0.0, src_w / 2)]
    med = [float(np.median(xs[max(i - 2, 0):i + 3])) for i in range(len(xs))]
    sm = [float(np.mean(med[max(i - 2, 0):i + 3])) for i in range(len(med))]
    return list(zip(ts, sm))


def track_expr(track, cw, src_w, lo=0):
    """[(초, 얼굴 x)] → 크롭 왼쪽 x 를 시간에 따라 직선으로 잇는 ffmpeg 식. lo = 크롭 왼쪽 x 최솟값."""
    pts = [(t, min(max(x - cw / 2, lo), src_w - cw)) for t, x in track]
    expr = f"{pts[-1][1]:.1f}"
    for (t0, x0), (t1, x1) in reversed(list(zip(pts, pts[1:]))):
        expr = f"if(lt(t,{t1:.3f}),{x0:.1f}+({x1 - x0:.1f})*(t-{t0:.3f})/{max(t1 - t0, 0.01):.3f},{expr})"
    return f"'if(lt(t,{pts[0][0]:.3f}),{pts[0][1]:.1f},{expr})'"


def face_x(src, start, end, default=None):
    """클립 구간에서 가장 큰 얼굴의 가로 중심(원본 픽셀)을 찾는다. OpenCV가 없거나 못 찾으면 화면 가운데."""
    src_w = int(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width", "-of", "csv=p=0", src], capture_output=True, text=True).stdout)
    if default is None:
        default = src_w // 2
    try:
        import cv2
        import numpy as np
        cv2.CascadeClassifier  # OpenCV 5.x 에는 없음 → 화면 가운데로
    except (ImportError, AttributeError):
        return default
    casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    prof = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
    xs = []
    for k in range(5):
        t = start + (end - start) * (k + 0.5) / 5
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", src, "-frames:v", "1",
                              "-vf", "scale=960:540", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                             capture_output=True).stdout
        if len(raw) != 960 * 540:
            continue
        g = np.frombuffer(raw, np.uint8).reshape(540, 960)
        faces = list(casc.detectMultiScale(g, 1.1, 5, minSize=(50, 50)))
        if not faces:
            faces = list(prof.detectMultiScale(g, 1.1, 5, minSize=(50, 50)))
            faces += [(960 - x - w, y, w, h) for x, y, w, h in prof.detectMultiScale(g[:, ::-1].copy(), 1.1, 5, minSize=(50, 50))]
        if faces:
            x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
            xs.append((x + w / 2) * src_w / 960)
    return int(sorted(xs)[len(xs) // 2]) if xs else default


# 앞 단어와 떨어지면 어색한 의존 명사 ("발랐을 | 때" 같은 끊김 방지)
BOUND_NOUNS = {"때", "수", "것", "거", "정도", "듯", "줄", "만큼", "적", "뿐", "데"}


def chunk_words(words, max_words=3, max_chars=12):
    chunk = []
    for w in words:
        bound = w["text"].rstrip(".,?!") in BOUND_NOUNS
        if chunk and not bound and (len(chunk) >= max_words or
                      len(" ".join(x["text"] for x in chunk + [w])) > max_chars):
            yield chunk
            chunk = []
        chunk.append(w)
        if w["text"].rstrip().endswith((".", "?", "!", ",")):
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def rounded_rect(w, h, r):
    """ASS 벡터 드로잉용 둥근 사각형 경로."""
    return (f"m {r} 0 l {w - r} 0 b {w} 0 {w} 0 {w} {r} l {w} {h - r} b {w} {h} {w} {h} {w - r} {h} "
            f"l {r} {h} b 0 {h} 0 {h} 0 {h - r} l 0 {r} b 0 0 0 0 {r} 0")


# 상단 제목 스타일 (2026-10-16 이호준이 시안 ② 선택): 아이보리 띠 + 로즈 1줄 + 코코아 2줄, 강조어(하늘색으로 적은 부분)는 핑크 형광펜.
# 스펙 "title_style": "classic" 이면 예전 검은 배경 + 노랑/흰/하늘색 제목 (classic_title_png).
IVORY = {"bg": (255, 246, 238), "l1": (226, 86, 120), "l2": (62, 42, 38), "hl": (255, 196, 210),
         "y1": 128, "y2": 212, "s1": 50, "s2": 68}


def title_png(spec, out):
    """아이보리 스타일 제목 띠(720x273 기준, 출력 배율만큼 크게 그린 PNG)를 그린다. 형광펜 위치를 글자 폭에 정확히 맞추려고 PIL로 그린다."""
    from PIL import Image, ImageDraw, ImageFont
    st = IVORY
    sc = OUT_SCALE
    im = Image.new("RGB", (round(W * sc), round(VIDEO_Y * sc)), st["bg"])
    d = ImageDraw.Draw(im)
    lines = [ln if not isinstance(ln, str) else [[ln, WHITE]] for ln in spec["title"]]
    for k, (runs, y, fname, size, color) in enumerate([
            (lines[0], st["y1"], "7Bold", spec.get("title_size1", st["s1"]), st["l1"]),
            (lines[1], st["y2"], "9Black", spec.get("title_size2", st["s2"]), st["l2"])]):
        y, size = y * sc, size * sc
        font = ImageFont.truetype(f"{FONT_DIR}/Paperlogy-{fname}.ttf", round(size))
        x = (W * sc - sum(d.textlength(t, font=font) for t, _ in runs)) / 2
        for t, c in runs:
            tw = d.textlength(t, font=font)
            # 하늘색으로 지정한 단어 = 형광펜 강조 (1줄도 가능: 1줄에서는 글자도 진하게)
            if c.upper() == CYAN and t.strip():
                lead = d.textlength(t[:len(t) - len(t.lstrip())], font=font)
                trail = d.textlength(t[len(t.rstrip()):], font=font)
                d.rounded_rectangle([x + lead - 6 * sc, y + 4 * sc, x + tw - trail + 6 * sc, y + size * 0.48],
                                    radius=round(6 * sc), fill=st["hl"])
            d.text((x, y), t, font=font, fill=(st["l2"] if k == 0 and c.upper() == CYAN else color), anchor="lm")
            x += tw
    im.save(out)
    return out


# 클래식(검은 띠) 제목 (2026-11-11 이호준이 가독성 시안 ② 선택): 가장 굵은 Paperlogy 9Black,
# 줄마다 띠 폭에 꽉 차도록 글자 크기를 자동으로 맞춘다 (최대 크기·최대 폭은 720 기준).
CLASSIC = {"y1": 137, "y2": 227, "s1": 80, "s2": 91, "w1": 653, "w2": 667, "min": 50}


def classic_title_png(spec, out):
    """클래식 스타일 제목 띠(검정 바탕, 1줄 노랑·2줄 흰색, 하늘색 강조어)를 PIL로 그린다."""
    from PIL import Image, ImageDraw, ImageFont
    st, sc = CLASSIC, OUT_SCALE
    im = Image.new("RGB", (round(W * sc), round(VIDEO_Y * sc)), (0, 0, 0))
    d = ImageDraw.Draw(im)
    path = f"{FONT_DIR}/Paperlogy-9Black.ttf"
    for k, default in enumerate([YELLOW, WHITE]):
        ln = spec["title"][k]
        runs = [[ln, default]] if isinstance(ln, str) else ln
        y = st[f"y{k + 1}"] * sc
        size = spec.get(f"title_size{k + 1}", st[f"s{k + 1}"])
        while True:
            font = ImageFont.truetype(path, round(size * sc))
            tw = sum(d.textlength(t, font=font) for t, _ in runs)
            if tw <= st[f"w{k + 1}"] * sc or size <= st["min"]:
                break
            size -= 1
        x = (W * sc - tw) / 2
        for t, c in runs:
            d.text((x, y), t, font=font, fill="#" + c, anchor="lm")
            x += d.textlength(t, font=font)
    im.save(out)
    return out


def title_line(parts):
    """[[텍스트, 색]] 또는 "텍스트" → ASS 인라인 색 태그."""
    if isinstance(parts, str):
        return parts
    return "".join(f"{{\\c{ass_color(c)}}}{t}" for t, c in parts)


def overlay_start(seg, ov):
    """포인트 그래픽이 뜨는 시각(초, 영상 전체 기준)."""
    a = seg["start"] + ov.get("at", 0.0) * (seg["end"] - seg["start"])
    if "at_word" in ov:
        hit = [w for w in seg["words"] if w["text"].startswith(ov["at_word"])]
        if hit:
            a = seg["start"] + hit[0]["start"]
    if "at_sec" in ov:
        a = seg["start"] + ov["at_sec"]
    return a


def sfx_events(spec, timeline):
    """효과음 목록 [(시각, 이름)].
    - 라벨·칩·큰 글씨가 뜰 때 "pop", 영상 아래 "↓ 재료 확인하기" 라벨은 "ding"
    - 내레이션에서 원본 발언으로 넘어가는 컷에 "whoosh"
    overlay의 "sfx"로 바꾸거나 null로 끌 수 있고, 스펙 최상위 "sfx": false면 전부 끈다."""
    if spec.get("sfx", True) is False:
        return []
    events = []
    for i, seg in enumerate(timeline):
        if (seg.get("type") == "original" and i > 0 and timeline[i - 1].get("type") != "original"
                and seg.get("sfx", "whoosh")):
            events.append((seg["start"], seg.get("sfx", "whoosh")))
        for ov in seg.get("overlay", []):
            cta = ov.get("y", 0) >= VIDEO_Y + VIDEO_H
            name = ov.get("sfx", "ding" if cta else "pop")
            if name:
                events.append((overlay_start(seg, ov), name))
    return sorted(events)


def render_sfx(events, total, out):
    """효과음들을 제자리에 놓은 트랙(wav, total초)을 만든다. 효과음이 없으면 None."""
    events = [(t, n) for t, n in events if (SFX_DIR / f"{n}.wav").exists()]
    if not events:
        return None
    ins, filt = [], []
    for i, (t, name) in enumerate(events):
        gain, peak = SFX.get(name, (-15, 0.0))
        ins += ["-i", str(SFX_DIR / f"{name}.wav")]
        delay = max(int(round((t - peak) * 1000)), 0)
        filt.append(f"[{i}:a]aformat=sample_rates=48000:channel_layouts=mono,volume={gain}dB,"
                    f"adelay={delay}:all=1[s{i}]")
    filt.append("".join(f"[s{i}]" for i in range(len(events))) +
                f"amix=inputs={len(events)}:normalize=0,apad=whole_dur={total:.3f}")
    subprocess.run(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(filt),
                    "-t", f"{total:.3f}", str(out)], check=True)
    return out


def build_ass(spec, timeline, total):
    fs = spec.get("caption_size", 60)
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 2",
        "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Title,{FONT},{TITLE_SIZE},{ass_color(WHITE)},{ass_color(WHITE)},{ass_color(BLACK)},"
        f"{ass_color(BLACK)},0,0,0,0,100,100,0,0,1,2,0,5,10,10,0,1",
        f"Style: Cap,{FONT},{fs},{ass_color(WHITE)},{ass_color(WHITE)},{ass_color(BLACK)},"
        f"{ass_color(BLACK, '80')},0,0,0,0,100,100,0,0,1,5,2,5,20,20,0,1",
        f"Style: CapY,{FONT},{fs},{ass_color(YELLOW)},{ass_color(YELLOW)},{ass_color(BLACK)},"
        f"{ass_color(BLACK, '80')},0,0,0,0,100,100,0,0,1,5,2,5,20,20,0,1",
        f"Style: Chip,{FONT},44,{ass_color(WHITE)},{ass_color(WHITE)},{ass_color(BLACK)},"
        f"{ass_color(BLACK)},0,0,0,0,100,100,0,0,3,8,0,5,0,0,0,1",
        f"Style: Big,{FONT},120,{ass_color(YELLOW)},{ass_color(YELLOW)},{ass_color(BLACK)},"
        f"{ass_color(BLACK, '60')},0,0,0,0,100,100,0,0,1,7,4,5,0,0,0,1",
        f"Style: Draw,{FONT},10,{ass_color(BLACK)},{ass_color(BLACK)},{ass_color(BLACK)},"
        f"{ass_color(BLACK)},0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
        f"Style: Label,{FONT},52,{ass_color(WHITE)},{ass_color(WHITE)},{ass_color(BLACK)},"
        f"{ass_color(BLACK)},0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def ev(start, end, style, text, layer=0):
        lines.append(f"Dialogue: {layer},{ass_time(start)},{ass_time(end)},{style},,0,0,0,,{text}")

    t1, t2 = spec["title"]
    if spec.get("title_style", "ivory") != "classic" or spec.get("title_png", True):
        t1 = t2 = None  # 제목은 title_png / classic_title_png 로 영상에 직접 얹는다 ("title_png": false면 예전 ASS 제목)
    tsize = spec.get("title_size", TITLE_SIZE)
    if t1 is not None:
        ev(0, total, "Title", f"{{\\pos({W // 2},{TITLE_Y1})\\fs{tsize}\\c{ass_color(YELLOW)}}}{title_line(t1)}")
        ev(0, total, "Title", f"{{\\pos({W // 2},{TITLE_Y2})\\fs{tsize}\\c{ass_color(WHITE)}}}{title_line(t2)}")

    # 얼굴·제품이 화면 가운데를 채우는 편은 자막을 영상 아래 검은 여백으로 내린다 (스펙 "caption_y")
    cap_y = spec.get("caption_y", CAPTION_Y)
    for seg in timeline:
        s0, s1 = seg["start"], seg["end"]
        # 얼굴 클로즈업 구간만 자막 위치를 바꿀 수 있다 (구간 "caption_y")
        cap_y = seg.get("caption_y", spec.get("caption_y", CAPTION_Y))
        if seg.get("type") == "original":
            for a, b, text in seg["captions"]:
                ev(a, b, "CapY", f"{{\\pos({W // 2},{cap_y})}}{text}", layer=2)
            chunks = []
        elif seg.get("lines"):
            # 대본에 적은 의미 단위대로 자막을 끊는다 (단어 수로 TTS 단어 타이밍에 맞춤)
            chunks, i = [], 0
            for line in seg["lines"]:
                n = len(line.split())
                chunks.append(seg["words"][i:i + n])
                i += n
            if i != len(seg["words"]):
                raise SystemExit(f"자막 줄 단어 수가 대본과 다름: {seg['text']}")
        else:
            chunks = list(chunk_words(seg["words"], max_chars=seg.get("max_chars", 12)))
        for i, chunk in enumerate(chunks):
            a = s0 + chunk[0]["start"]
            b = s0 + chunks[i + 1][0]["start"] if i + 1 < len(chunks) else s1
            # "lines"가 있으면 대본 표기 그대로 보여 준다 (TTS용 '75킬로' → 자막 '75kg')
            shown = seg["lines"][i] if seg.get("lines") else " ".join(w["text"] for w in chunk)
            text = shown.rstrip(".,")
            ev(a, b, "Cap", f"{{\\pos({W // 2},{cap_y})}}{text}", layer=2)

        for ov in seg.get("overlay", []):
            a = overlay_start(seg, ov)
            s1 = seg["start"] + ov.get("until", 1.0) * (seg["end"] - seg["start"])
            if ov["type"] == "label":
                # 반투명 둥근 라벨: 짧게(기본 1.8초) 떴다가 사라진다
                b = a + ov.get("dur", 1.8)
                size = ov.get("size", 52)
                parts = ov["text"] if isinstance(ov["text"], list) else [[ov["text"], WHITE]]
                plain = "".join(t for t, _ in parts)
                tw = sum(size * (0.95 if ord(ch) > 0x3000 else 0.55) for ch in plain)
                bw, bh = int(tw + size * 1.3), int(size * 1.75)
                y = ov.get("y", VIDEO_Y + 103)
                fade = "\\fad(150,150)"
                ev(a, b, "Draw", f"{{\\pos({W // 2 - bw // 2},{y - bh // 2})\\p1\\c{ass_color(BLACK)}"
                                 f"\\1a&H50&{fade}}}{rounded_rect(bw, bh, bh // 2)}", layer=4)
                ev(a, b, "Label", f"{{\\pos({W // 2},{y})\\fs{size}{fade}}}{title_line(parts)}", layer=5)
                continue
            if ov["type"] == "arrow":
                # 방향 화살표: 면봉·손이 움직이는 방향(위→아래, 아래→위)을 dur초 동안 그 방향으로 미끄러지며 보여 준다
                b = a + ov.get("dur", 1.6)
                sgn = 1 if ov.get("dir", "down") == "down" else -1
                L, ms = ov.get("length", 60), int(ov.get("dur", 1.6) * 1000)
                x, y = ov["x"], ov["y"]
                shape = " ".join(f"{px} {py * sgn}" for px, py in
                                 [(-13, -65), (13, -65), (13, 15), (40, 15), (0, 70), (-40, 15), (-13, 15)])
                ev(a, b, "Draw", f"{{\\an5\\move({x},{y - sgn * L // 2},{x},{y + sgn * L // 2},0,{ms})"
                                 f"\\p1\\c{ass_color(ov.get('color', YELLOW))}\\3c{ass_color(BLACK)}\\bord3"
                                 f"\\fad(120,200)}}m {shape.split(' ', 2)[0]} {shape.split(' ', 2)[1]} l "
                                 f"{shape.split(' ', 2)[2]}", layer=4)
                continue
            if ov["type"] == "chips":
                items, per_row = ov["items"], ov.get("per_row", 4)
                y0 = ov.get("y", cap_y - 170)
                n_rows = (len(items) + per_row - 1) // per_row
                for i, it in enumerate(items):
                    row, col = divmod(i, per_row)
                    n_in_row = min(per_row, len(items) - row * per_row)
                    gap = ov.get("gap", 165)
                    x = W // 2 + int((col - (n_in_row - 1) / 2) * gap)
                    y = y0 - (n_rows - 1 - row) * 78
                    appear = a + (i * ov.get("stagger", 0.0))
                    text = it["text"]
                    tag = (f"{{\\pos({x},{y})\\3c{ass_color(it.get('color', 'E53935'))}"
                           f"\\fs{ov.get('size', 44)}\\fad(120,0)}}")
                    ev(appear, s1, "Chip", tag + text, layer=1)
                    if it.get("cross"):
                        # 칩 오른쪽 위에 빨간 X 표시
                        cx, cy = x + int(len(text) * ov.get("size", 44) * 0.5) + 24, y - 26
                        ev(appear + 0.25, s1, "Big",
                           f"{{\\pos({cx},{cy})\\fs64\\c{ass_color('FF2D2D')}\\3c{ass_color(WHITE)}\\bord4"
                           f"\\fscx70\\fscy70\\t(0,120,\\fscx100\\fscy100)}}X", layer=3)
            elif ov["type"] == "big":
                y = ov.get("y", VIDEO_Y + 230)
                ev(a, s1, "Big", f"{{\\pos({W // 2},{y})\\fad(100,0)\\fscx80\\fscy80"
                                 f"\\t(0,150,\\fscx100\\fscy100)}}{title_line(ov['text'])}", layer=1)
    return "\n".join(lines) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("spec")
    p.add_argument("--tts", help="typecast_tts.py 결과 폴더 (01.wav, 01.json …)")
    p.add_argument("--out", required=True)
    p.add_argument("--rate", type=float, default=7.0, help="TTS 없을 때 초당 글자 수 추정치")
    p.add_argument("--no-sfx", action="store_true", help="효과음 없이 렌더링")
    p.add_argument("--res", type=int, choices=[720, 1080], default=1080,
                   help="출력 가로 해상도 (기본 1080 = 1080x1920 고화질)")
    args = p.parse_args()
    global OUT_SCALE
    OUT_SCALE = args.res / W
    OW, OH = args.res, round(H * OUT_SCALE)

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    # 원본이 여러 개면 "sources": {"a": 경로, …} 로 이름을 붙이고 클립·파트에 "src": "a" 로 고른다
    sources = spec.get("sources", {})
    src_of = lambda c: sources[c["src"]] if c.get("src") else spec["source"]
    work = Path(tempfile.mkdtemp(prefix="short_"))

    # 1) 구간별 길이와 단어 타이밍
    #    내레이션 구간은 TTS 파일(01, 02 … 내레이션 순서), 원본 구간은 원본 영상의 소리와 화면을 그대로 쓴다.
    timeline, t, voices, k = [], 0.0, [], 0
    for seg in spec["segments"]:
        if seg.get("type") == "original":
            parts = seg["parts"]
            d = sum(p["end"] - p["start"] for p in parts)
            caps, off = [], t
            for p in parts:
                for a, b, text in seg.get("captions", []):
                    # 파트 경계를 넘는 자막은 다음 파트에서도 이어서 보여 준다
                    lo, hi = max(a, p["start"]), min(b, p["end"])
                    if hi - lo < 0.05:
                        continue
                    piece = (off + lo - p["start"], off + hi - p["start"], text)
                    if caps and caps[-1][2] == text and abs(caps[-1][1] - piece[0]) < 0.05:
                        caps[-1] = (caps[-1][0], piece[1], text)
                    else:
                        caps.append(piece)
                off += p["end"] - p["start"]
            wav = work / f"orig_{len(timeline):02}.wav"
            extract_original(src_of, parts, wav)
            voices.append(wav)
            timeline.append({**seg, "clips": parts, "start": t, "end": t + d, "words": [],
                             "captions": caps})
            t += d
            continue
        k += 1
        found = [f for f in sorted(Path(args.tts).glob(f"{k:02}.*"))
                 if f.suffix.lower() in (".wav", ".mp3", ".m4a")] if args.tts else []
        if args.tts and not found:
            sys.exit(f"{args.tts}에 {k:02}번 내레이션 음성(wav/mp3/m4a)이 없습니다")
        if found:
            wav = found[0]
            meta = Path(args.tts) / f"{k:02}.json"
            d = duration(wav)
            words = json.loads(meta.read_text(encoding="utf-8"))["words"] if meta.exists() else None
            if not words:
                words = words_from_audio(seg["text"], wav, d)
        else:
            words, d = estimate_words(seg["text"], args.rate)
            wav = work / f"silence_{k:02}.wav"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                            "-t", f"{d:.3f}", str(wav)], check=True)
        voices.append(wav)
        timeline.append({**seg, "start": t, "end": t + d, "words": words})
        t += d
    total = t

    # 2) 컷 편집: 문장 길이를 클립들에 나눠 배정 → 720x774
    crop = spec.get("crop", {"y": 100, "h": 730})
    ch = crop["h"]
    cw = round(ch * W / VIDEO_H) // 2 * 2
    inputs, filters, labels, n = [], [], [], 0
    durs = []  # 컷마다 길이 (부드러운 전환 계산용)
    cuts_of, width_of = {}, {}
    for seg in timeline:
        d = seg["end"] - seg["start"]
        clips = seg["clips"]
        # "speed": 0.6 이면 그 클립을 0.6배속(느리게)으로 보여 준다. 내레이션 클립은 느려진 만큼 길게 센다
        sp_of = lambda c: c.get("speed", 1.0) if seg.get("type") != "original" else 1.0
        lens = [(c["end"] - c["start"]) / sp_of(c) for c in clips]
        for c, ln in zip(clips, lens):
            cd = d * ln / sum(lens)
            if cd > ln + 0.05:
                print(f"경고: {c['start']}~{c['end']} 클립이 {cd - ln:.2f}s 부족해 마지막 프레임을 늘립니다",
                      file=sys.stderr)
            src = src_of(c)
            if src not in cuts_of:
                last = max(k["end"] for sg in timeline for k in sg["clips"] if src_of(k) == src) + 1
                cuts_of[src] = scene_cuts(src, last)
                width_of[src] = int(subprocess.run(
                    ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width",
                     "-of", "csv=p=0", src], capture_output=True, text=True).stdout)
            cuts, src_w = cuts_of[src], width_of[src]
            if c.get("video"):
                # 다른 영상 파일(2560px 픽사베이 등)은 그 파일의 가로 폭으로 크롭 위치를 맞춘다
                if c["video"] not in width_of:
                    width_of[c["video"]] = int(subprocess.run(
                        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width",
                         "-of", "csv=p=0", c["video"]], capture_output=True, text=True).stdout)
                src_w = width_of[c["video"]]
            # 클립마다 크롭 높이를 바꿀 수 있다 ("h"): 손에 든 제품을 숨기려고 얼굴 쪽만 확대할 때
            ch_c = c.get("h", ch)
            cw_c = round(ch_c * W / VIDEO_H) // 2 * 2
            cx = c.get("x", 0 if c.get("image") else "auto")
            if cx == "auto":
                # vstart 가 있으면 실제로 보여 줄 화면 구간에서 얼굴을 찾는다
                fs = c.get("vstart", c["start"])
                cx = face_x(src, fs, fs + cd)
                print(f"얼굴 위치 자동: {c['start']:.2f}~{c['start'] + cd:.2f} → x={cx}", file=sys.stderr)
            track = None
            if cx == "track":
                # 인물이 컷 안에서 좌우로 움직이면 얼굴을 따라 크롭이 부드럽게 움직인다
                fs = c.get("vstart", c["start"])
                # "track_off": 얼굴 검출 상자가 머리카락 쪽으로 쏠릴 때 보정 (음수면 인물이 오른쪽으로)
                track = [(tt, xx + c.get("track_off", 0)) for tt, xx in face_track(src, fs, fs + cd, xrange=c.get("track_range"))]
                cx = int(sum(x for _, x in track) / len(track))
                print(f"얼굴 따라가기: {c['start']:.2f}~{c['start'] + cd:.2f} → x " +
                      " ".join(f"{x:.0f}" for _, x in track[::4]), file=sys.stderr)
            # "x_min": 크롭 왼쪽 끝을 이 값 이상으로 (왼쪽 위 방송 배너가 크롭에 걸리지 않게)
            lo = c.get("x_min", 0)
            x = min(max(cx - cw_c // 2, lo), src_w - cw_c)
            xexpr = str(x)
            if track:
                xexpr = track_expr(track, cw_c, src_w, lo)
            if "x_to" in c:
                # 인물이 화면 밖으로 움직이면 컷 안에서 크롭 위치를 x → x_to 로 천천히 옮긴다(패닝)
                x1 = min(max(c["x_to"] - cw_c // 2, 0), src_w - cw_c)
                xexpr = f"'{x}+({x1 - x})*min(t/{max(cd, 0.1):.3f},1)'"
            if c.get("video"):
                # 다른 영상 파일(사용자가 준 GIF·영상)의 start~end 구간을 그대로 쓴다.
                # 원본 발언 파트에 쓸 때는 소리는 start~end 원본, 화면은 이 파일의 vstart부터
                inputs += ["-ss", f"{c.get('vstart', c['start']):.3f}", "-t", f"{cd:.3f}", "-i", c["video"]]
                filters.append(
                    f"[{n}:v]crop={cw_c}:{ch_c}:{x}:{c.get('y', crop['y'])},scale={W}:{VIDEO_H}:flags=lanczos,"
                    f"fps={FPS},setsar=1,tpad=stop_mode=clone:stop_duration=3,trim=duration={cd:.3f},"
                    f"setpts=PTS-STARTPTS[v{n}]")
                labels.append(f"[v{n}]"); durs.append(cd)
                n += 1
                continue
            # 클립이 문장보다 짧으면 끝 프레임을 늘린다 (원본을 클립 끝 너머까지 읽으면 다음 장면이 섞임)
            sp = c.get("speed", 1.0)
            vs, lead, vd = avoid_slivers(c["start"], min(cd, ln) * sp, cuts)
            if "vstart" in c:
                # 소리는 이 구간 그대로, 화면만 다른 시각에서 가져온다 (손에 든 제품·원본 큰 자막을 피할 때)
                vs, lead, vd = c["vstart"], 0.0, cd * sp
            if c.get("hold"):
                # 앞부분 화면이 쓸 수 없을 때(검은 화면, 다른 인물): 소리는 그대로 두고 hold초 뒤 첫 프레임으로 채운다
                vs, lead, vd = c["start"] + c["hold"], c["hold"], max(cd - c["hold"], 0.04)
            if lead > 0.02 or vd < cd - 0.02:
                print(f"짧은 장면 조각 제거: {c['start']:.2f}~{c['start'] + cd:.2f} → 화면 {vs:.2f}~{vs + vd:.2f}",
                      file=sys.stderr)
            # 스티커·로고 가리기: 스펙 전체 "delogo" 또는 클립별 "delogo" (원본 픽셀 x:y:w:h → 주변색으로 메움)
            dl = c.get("delogo", spec.get("delogo"))
            pre = ""
            if dl:
                # 움직이는 물체(손에 든 병)의 스티커: [[x, y, w, h, 시작초, 끝초], …] (클립 화면 시작 기준 초)
                boxes = [dl.split(":")] if isinstance(dl, str) else (dl if isinstance(dl[0], list) else [dl])
                for b in boxes:
                    en = f":enable='between(t,{b[4]},{b[5]})'" if len(b) > 4 else ""
                    pre += f"delogo=x={b[0]}:y={b[1]}:w={b[2]}:h={b[3]}{en},"
            if c.get("image"):
                # 외부 사진(픽사베이 등 무료 자료): 화면을 꽉 채우게 자르고 천천히 확대. fx = 가로 중심(0~1)
                frames = max(int(round(cd * FPS)), 1)
                inputs += ["-loop", "1", "-t", f"{cd + 0.5:.3f}", "-i", c["image"]]
                filters.append(
                    f"[{n}:v]trim=end_frame=1,scale={W * SS}:{VIDEO_H * SS}:force_original_aspect_ratio=increase:"
                    f"flags=lanczos,crop={W * SS}:{VIDEO_H * SS}:'(iw-{W * SS})*{c.get('fx', 0.5)}':"
                    f"'(ih-{VIDEO_H * SS})*{c.get('fy', 0.5)}',setsar=1,"
                    f"zoompan=z='1+{c.get('zoom', 0.08)}*on/{frames}':d={frames}:"
                    f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W * SS}x{VIDEO_H * SS}:fps={FPS},scale={W}:{VIDEO_H}:flags=area,"
                    f"trim=duration={cd:.3f},setpts=PTS-STARTPTS[v{n}]")
                labels.append(f"[v{n}]"); durs.append(cd)
                n += 1
                continue
            if c.get("still"):
                # 정지 화면 + 천천히 확대(켄 번스): 움직이는 원본에 자막·다른 장면이 섞일 때 깨끗한 한 장면만 쓴다
                frames = max(int(round(cd * FPS)), 1)
                inputs += ["-ss", f"{c.get('vstart', c['start']):.3f}", "-i", src]
                filters.append(
                    f"[{n}:v]trim=end_frame=1,{pre}crop={cw_c}:{ch_c}:{x}:{c.get('y', crop['y'])},"
                    f"scale={W * SS}:{VIDEO_H * SS}:flags=lanczos,setsar=1,"
                    f"zoompan=z='1+{c.get('zoom', 0.08)}*on/{frames}':d={frames}:"
                    f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W * SS}x{VIDEO_H * SS}:fps={FPS},scale={W}:{VIDEO_H}:flags=area,"
                    f"trim=duration={cd:.3f},setpts=PTS-STARTPTS[v{n}]")
                labels.append(f"[v{n}]"); durs.append(cd)
                n += 1
                continue
            inputs += ["-ss", f"{vs:.3f}", "-t", f"{vd:.3f}", "-i", src]
            if c.get("fit"):
                # 가로로 긴 장면(플랭크처럼 누운 동작): 넓게 자른 원본("w" 원본 픽셀)을 칸 안에 통째로 넣고,
                # 남는 위아래는 같은 화면을 흐리게 깔아 채운다
                fw = min(c["fit"], src_w) // 2 * 2
                fx = min(max(cx - fw // 2, 0), src_w - fw)
                filters.append(
                    f"[{n}:v]{pre}crop={fw}:{ch_c}:{fx}:{c.get('y', crop['y'])},fps={FPS},setsar=1,"
                    f"tpad=start_mode=clone:start_duration={lead:.3f}:stop_mode=clone:stop_duration=3,"
                    f"trim=duration={cd:.3f},setpts=PTS-STARTPTS,split[f{n}][b{n}];"
                    f"[b{n}]scale={W}:{VIDEO_H}:force_original_aspect_ratio=increase,crop={W}:{VIDEO_H},"
                    f"gblur=sigma=24,eq=brightness=-0.12[bg{n}];"
                    f"[f{n}]scale={W}:{VIDEO_H}:force_original_aspect_ratio=decrease:flags=lanczos[fg{n}];"
                    f"[bg{n}][fg{n}]overlay=(W-w)/2:(H-h)/2,setsar=1[v{n}]")
                labels.append(f"[v{n}]"); durs.append(cd)
                n += 1
                continue
            slow = f"setpts=(PTS-STARTPTS)/{sp},fps={FPS}," if sp != 1.0 else ""
            yv = c.get('y', crop['y'])
            if xexpr.startswith("'"):
                # 움직이는 크롭(팬·얼굴 따라가기): 원본 픽셀 단위(4:2:0은 2px)로 크롭이 뚝뚝 움직여 화면이 버벅여 보인다
                # (2026-11-13 이호준 지적) → 4배로 키운 뒤 크롭해서 1/4픽셀 단위로 부드럽게 움직인다
                k = 4
                cropf = (f"scale=iw*{k}:ih*{k}:flags=bicubic,"
                         f"crop={cw_c * k}:{ch_c * k}:'{k}*({xexpr.strip(chr(39))})':{yv * k},")
            else:
                cropf = f"crop={cw_c}:{ch_c}:{xexpr}:{yv},"
            filters.append(
                f"[{n}:v]{slow}{pre}{cropf}scale={W}:{VIDEO_H}:flags=lanczos,"
                f"fps={FPS},setsar=1,tpad=start_mode=clone:start_duration={lead / sp:.3f}:stop_mode=clone:stop_duration=3,"
                f"trim=duration={cd:.3f},"
                f"setpts=PTS-STARTPTS[v{n}]")
            labels.append(f"[v{n}]"); durs.append(cd)
            n += 1
    # 아이보리 스타일은 영상 아래 띠도 위 제목 띠와 같은 아이보리로 채운다 (2026-10-22 이호준)
    bg = "black" if spec.get("title_style", "ivory") == "classic" else "0x%02X%02X%02X" % IVORY["bg"]
    # "dissolve": 0.25 → 컷과 컷 사이를 짧게 겹쳐 부드럽게 넘긴다 (2026-12-01 이호준: 화면 전환이 너무 휙 넘어감).
    # 다음 컷은 원래 시작 시각에 서서히 나타나고, 앞 컷은 마지막 프레임을 dissolve초 늘려 겹친다 → 전체 길이·소리 싱크 그대로
    dz = spec.get("dissolve", 0)
    # "sharpen": true → 저화질(720p·저비트레이트) 원본을 크게 확대할 때 블록 노이즈를 살짝 눌러 주고 윤곽을 또렷하게
    # (2026-12-03 이호준 "화질은 이게 최선이야?"). 문자열이면 그 ffmpeg 필터를 그대로 쓴다.
    sh = spec.get("sharpen")
    post = "" if not sh else "," + (sh if isinstance(sh, str) else "hqdn3d=1.2:1.2:4:4,unsharp=5:5:0.9:5:5:0.0")
    if dz and n > 1:
        # 사진·정지 화면(zoompan) 컷은 시간축이 달라 xfade가 영상을 거기서 끊어 버린다 → 모든 컷의 시간축을 맞춘다
        for i in range(n):
            filters.append(f"{labels[i]}fps={FPS},settb=1/{FPS},setpts=N/({FPS}*TB)[u{i}]")
        labels = [f"[u{i}]" for i in range(n)]
        for i in range(n - 1):
            filters.append(f"{labels[i]}tpad=stop_mode=clone:stop_duration={dz:.3f}[w{i}]")
        cur, off = "[w0]", 0.0
        for i in range(1, n):
            off += durs[i - 1]
            src_i = f"[w{i}]" if i < n - 1 else labels[i]
            filters.append(f"{cur}{src_i}xfade=transition=fade:duration={dz:.3f}:offset={off:.3f}[x{i}]")
            cur = f"[x{i}]"
        filters.append(f"{cur}pad={W}:{H}:0:{VIDEO_Y}:{bg},scale={OW}:{OH}:flags=lanczos{post},setsar=1[cut]")
    else:
        filters.append("".join(labels) + f"concat=n={n}:v=1:a=0,"
                       f"pad={W}:{H}:0:{VIDEO_Y}:{bg},scale={OW}:{OH}:flags=lanczos{post},setsar=1[cut]")
    ass = work / "overlay.ass"
    ass.write_text(build_ass(spec, timeline, total), encoding="utf-8")
    classic = spec.get("title_style", "ivory") == "classic"
    if not classic or spec.get("title_png", True):
        png = classic_title_png(spec, work / "title.png") if classic else title_png(spec, work / "title.png")
        inputs += ["-loop", "1", "-i", str(png)]
        filters.append(f"[cut][{n}:v]overlay=0:0:shortest=1[cut2]")
        filters.append(f"[cut2]ass={ass}:fontsdir={FONT_DIR}[vout]")
    else:
        filters.append(f"[cut]ass={ass}:fontsdir={FONT_DIR}[vout]")
    video = work / "video.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", ";".join(filters),
                    "-map", "[vout]", "-t", f"{total:.3f}", *VIDEO_ENC, str(video)], check=True)

    # 3) 오디오: 내레이션 + 원본 발언을 순서대로 이어 붙여 말소리 트랙 → BGM 믹스(말소리 구간 덕킹)
    voice = work / "voice.wav"
    ins = sum((["-i", str(v)] for v in voices), [])
    pre = "".join(f"[{i}:a]aformat=sample_rates=48000:channel_layouts=mono[a{i}];" for i in range(len(voices)))
    subprocess.run(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex",
                    pre + "".join(f"[a{i}]" for i in range(len(voices))) + f"concat=n={len(voices)}:v=0:a=1",
                    str(voice)], check=True)
    mix = work / "mix.wav"
    sfx = render_sfx(sfx_events(spec, timeline), total, work / "sfx.wav") if not args.no_sfx else None
    if sfx:
        print(f"효과음 {len(sfx_events(spec, timeline))}개: " +
              ", ".join(f"{t:.1f}s {n}" for t, n in sfx_events(spec, timeline)))
    subprocess.run([sys.executable, str(TOOLS / "mix_audio.py"), str(voice), "--out", str(mix),
                    *(["--sfx", str(sfx)] if sfx else [])], check=True)
    audio, afilter = ["-i", str(mix)], []

    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), *audio, *afilter,
                    "-map", "0:v", "-map", "1:a", "-t", f"{total:.3f}", "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-movflags", "+faststart", args.out],
                   check=True)
    # 검사용 부산물: 자막 파일과 BGM 없는 말소리 트랙 (tools/qc_short.py 가 사용)
    shutil.copy(ass, Path(args.out).with_suffix(".ass"))
    shutil.copy(voice, Path(args.out).with_suffix(".voice.wav"))
    print(f"완료: {args.out} ({total:.2f}s, {n}컷)")


if __name__ == "__main__":
    main()
