"""PornHub 片頭自動切割工具.

拖入檔案或資料夾:
- 遞迴辨識影片檔
- 偵測開頭片頭 (logo 動畫與正片之間的硬切換),並逐幀掃描修正到 logo 殘留完全消失
- 切點後重編 (GPU NVENC 優先,碼率跟隨源檔),切點完全精準無凍格、無 logo 閃幀
- 有片頭:切好的放 <資料夾>/cut/,原檔移到 <資料夾>/original/
- 沒片頭:不動,清單上標示
"""

from __future__ import annotations

import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from tkinter import StringVar, filedialog
from pathlib import Path

import customtkinter as ctk
from tkinterdnd2 import DND_FILES, TkinterDnD

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".m4v", ".mov", ".avi", ".flv", ".wmv", ".ts"}

# 偵測參數 (PornHub 片頭通常 3~5 秒)
DETECT_WINDOW = 15.0      # 只分析前 15 秒
CUT_MIN, CUT_MAX = 0.8, 8.0   # 片頭結束點合理範圍
MIN_SCORE = 8.0           # scdet 分數門檻 (0-100)
STABLE_GAP = 2.0          # 切換後須安穩幾秒才算正片開始


def _run(args: list[str]) -> subprocess.CompletedProcess:
    # CREATE_NO_WINDOW:pythonw 下跑 ffmpeg/ffprobe 會閃 CMD 視窗,抑制掉
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)


def probe_video(path: Path) -> bool:
    """確認有视频流;回傳 False 則跳過."""
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error",
              "-select_streams", "v", "-show_entries", "stream=index",
              "-of", "csv=p=0", str(path)])
    return r.returncode == 0 and r.stdout.strip() != ""


def detect_intro_cut(path: Path) -> float | None:
    """找片頭結束時間點;回傳 None 表示未發現片頭.

    用 scdet filter 列出前 15 秒所有場景切換 (score/time 都在 stderr),
    切點條件:分數夠高、落在合理範圍、之後 STABLE_GAP 秒無切換 (正片開頭是長鏡頭).
    """
    r = _run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
              "-t", str(DETECT_WINDOW), "-i", str(path),
              "-vf", "scdet=threshold=5", "-an", "-f", "null", "-"])
    changes = [(float(t), float(s)) for s, t in
               re.findall(r"lavfi\.scd\.score:\s*([0-9.]+),\s*lavfi\.scd\.time:\s*([0-9.]+)", r.stderr)]
    changes.sort()
    candidates = []
    for i, (t, s) in enumerate(changes):
        if s < MIN_SCORE or not (CUT_MIN <= t <= CUT_MAX):
            continue
        nxt = changes[i + 1][0] if i + 1 < len(changes) else DETECT_WINDOW
        if nxt - t >= STABLE_GAP:
            candidates.append((s, t))
    if not candidates:
        return None
    # 取最早的穩定切點:PH logo 刀常在 3.1s,後方正片內的大切換(如黑屏轉正景)
    # 分數常更高,取最高分反而會多砍
    return min(candidates, key=lambda c: c[1])[1]


def _frame_dur(path: Path) -> float:
    """單幀時長(秒).scdet 報的切換 pts = logo 最後一幀,須往後挪一幀才進入正片."""
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams", "v:0",
              "-show_entries", "stream=avg_frame_rate", "-of", "csv=p=0", str(path)])
    s = r.stdout.strip()
    try:
        num, _, den = s.partition("/")
        f = float(num) / float(den or 1)
        return 1.0 / f if f > 0.1 else 1 / 30.0
    except (ValueError, ZeroDivisionError):
        return 1 / 30.0


def effective_cut(path: Path, cut: float) -> float:
    """實際下刀點:從 scdet 切換點向前掃描,直到連續 10 幀都脫離 logo.

    PH 片頭結尾有三種形態,固定挪幀數都沒用:
    - 硬切:切換幀就是 logo 尾幀(挪 1 幀即可)
    - 淡出:之後好幾幀是半透明 logo 漸層(A Mood 淡出長達 0.8 秒)
    - 一閃回跳:切到正片後又閃回 logo 再回正片(Schoolgirl 案)
    參考幀 = 切點處的 logo 尾幀(scdet 報的 pts 就是它,鐵證實測)。
    門檻不用定值:部分源的內容亮度剖面接近 logo(穩態差僅 22),
    定值 20 會誤判;改採「窗口尾段穩態差的 0.6 倍」為門檻。
    blend 是 framesync:兩邊 fps=30 + shortest=1,否則 ref 循環流灌
    重複尾樣本、時間軸錯亂(本 nightly 無 duration 選項)。
    時間由 metadata pts_time 精確換算(髒 VFR 源每秒幀數會變)。
    自校正:掃描後再驗候選切點後 0.5 秒有無 logo 相似幀(忽略第 0
    幀,閃回案它是正片),有就往後推,上限切點+2.5 秒。
    """
    fd = _frame_dur(path)
    span = 1.5
    with tempfile.TemporaryDirectory(prefix="phcut_ref_") as td:
        ref = Path(td) / "ref.png"
        r = _run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                  "-i", str(path),
                  "-filter_complex",
                  f"[0:v]trim=start={max(0.0, cut - 0.001):.6f}:duration={fd},setpts=N/FRAME_RATE/TB",
                  "-frames:v", "1", str(ref)])
        if r.returncode != 0 or not ref.exists():
            return cut + fd
        stats = _frame_stats(_run([
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-i", str(path),
            "-loop", "1", "-framerate", "30", "-t", f"{span + 0.5:.3f}", "-i", str(ref),
            "-filter_complex",
            f"[0:v]trim=start={cut:.6f}:duration={span},fps=30,setpts=PTS-STARTPTS[a];"
            "[1:v]setpts=PTS-STARTPTS[b];"
            "[a][b]blend=all_mode=difference:shortest=1,signalstats,"
            "metadata=print:key=lavfi.signalstats.YAVG:file=-[d]",
            "-map", "[d]", "-f", "null", "-"]).stdout)
        if len(stats) < 12:
            cand = cut + fd
        else:
            thr = _logo_thr(stats)
            ys = [y for _, y in stats]
            cand = cut + fd
            for k in range(1, len(ys) - 9):  # 第 0 幀=參考幀本身,略過
                if all(y >= thr for y in ys[k:k + 10]):
                    cand = cut + stats[k][0]
                    break
        limit = cut + 2.5
        for _ in range(4):
            n, last_t = _head_dirty(path, ref, cand)
            if n < 3 or last_t is None:  # 零星 1~2 幀相似視為正片暗幀,不推
                break
            cand = min(cand + last_t + fd, limit)
        return cand


def _logo_thr(stats: list[tuple[float, float]]) -> float:
    """logo 判定門檻:窗口尾段(已是正片)差分值中位數 × 0.6,下限 8."""
    tail = sorted(y for _, y in stats[-15:])
    return max(8.0, 0.6 * tail[len(tail) // 2])


def _frame_stats(stdout: str) -> list[tuple[float, float]]:
    """解 blend metadata print 輸出:[(pts_time, YAVG), ...]."""
    out: list[tuple[float, float]] = []
    t = 0.0
    for ln in stdout.splitlines():
        m = re.search(r"pts_time:([0-9.eE+-]+)", ln)
        if m:
            t = float(m.group(1))
            continue
        m = re.search(r"YAVG=([0-9.]+)", ln)
        if m:
            out.append((t, float(m.group(1))))
    return out


def _head_dirty(path: Path, ref: Path, start: float) -> tuple[int, float | None]:
    """[start, start+0.5s] 逐幀 vs logo 參考幀:回 (相似幀數, 最後相似幀相對秒).

    第 0 幀永遠略過:一閃回跳型(Schoolgirl)第 0 幀已是正片,不能據此判斷。
    兩邊 fps=30 + blend shortest=1 對齊幀序;時間以 pts_time 換算。
    """
    stats = _frame_stats(_run([
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        "-i", str(path),
        "-loop", "1", "-framerate", "30", "-t", "0.9", "-i", str(ref),
        "-filter_complex",
        f"[0:v]trim=start={start:.6f}:duration=0.5,fps=30,setpts=PTS-STARTPTS[a];"
        "[1:v]setpts=PTS-STARTPTS[b];"
        "[a][b]blend=all_mode=difference:shortest=1,signalstats,"
        "metadata=print:key=lavfi.signalstats.YAVG:file=-[d]",
        "-map", "[d]", "-f", "null", "-"]).stdout)
    if len(stats) < 8:
        return 0, None
    thr = _logo_thr(stats)
    ks = [t for t, y in stats[1:] if y < thr]
    return len(ks), (ks[-1] if ks else None)


def _has_audio(path: Path) -> bool:
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error",
              "-select_streams", "a", "-show_entries", "stream=index",
              "-of", "csv=p=0", str(path)])
    return r.returncode == 0 and r.stdout.strip() != ""


def _stream_bitrate(path: Path, sel: str) -> int:
    """流平均位元率 bps;取不到回 0."""
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams", sel,
              "-show_entries", "stream=bit_rate", "-of", "csv=p=0", str(path)])
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def _format_bitrate(path: Path) -> int:
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error",
              "-show_entries", "format=bit_rate", "-of", "csv=p=0", str(path)])
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def cut_reencode(src: Path, dst: Path, cut: float,
                 encoder: str = "auto", threads: int = 0) -> bool:
    """精準切點:trim/atrim filter 切開後重編寫出.

    此 nightly 版所有 seek+copy 分段方案的時間戳都不可控(輸入端 seek 對部分檔案
    跳過切點或不歸零、輸出端 ss 與音訊不同軸、concat 偏移算錯 → 開頭凍格/跳片段)。
    filter 時間軸語義則完全確定:trim start 與 scdet 同軸(自流起點相對時間)、
    setpts 減固定常數保證時間戳歸零、音訊同圖同軸保證同步。
    實測首包 0、音訊差 0.023s、內容 SSIM≈0.97。

    碼率跟隨源檔(源已是高壓縮線上影片,固定 crf 反而會膨脹 2~4 倍):
    取源視頻平均碼率做 ABR 目標,輸出大小 ≈ 源檔 × 剩餘時長比例。
    """
    if _has_audio(src):
        # setpts 用固定常數減而非 STARTPTS:部分 PH 檔視頻參數中途變化會讓 filter 圖
        # 拆成兩條子鏈,STARTPTS 各自重算 → 兩段時間戳重疊,muxer 丟掉數千幀(實測少 121s)
        fc = (f"[0:v]trim=start={cut:.6f},setpts=PTS-{cut:.6f}/TB[v];"
              f"[0:a]atrim=start={cut:.6f},asetpts=PTS-{cut:.6f}/TB[a]")
        maps = ["-map", "[v]", "-map", "[a]"]
    else:
        fc = f"[0:v]trim=start={cut:.6f},setpts=PTS-{cut:.6f}/TB[v]"
        maps = ["-map", "[v]"]

    vbr = _stream_bitrate(src, "v:0")
    abr = _stream_bitrate(src, "a:0")
    if not vbr:  # 部分 PH 檔 stream 層 bit_rate 欄位缺失,退回 format 總碼率減音軌
        fmt = _format_bitrate(src)
        if fmt:
            vbr = max(fmt - max(abr, 128_000), 300_000)
    if 300_000 <= vbr:  # 過低碼率的源 ABR 品質不穩,退回固定品質
        vb = f"{vbr}"
        encoders = (
            ["-c:v", "h264_nvenc", "-preset", "p6", "-rc", "vbr", "-b:v", vb,
             "-maxrate", f"{int(vbr * 1.5)}", "-bufsize", f"{vbr * 2}", "-pix_fmt", "yuv420p"],
            ["-c:v", "libx264", "-preset", "veryfast", "-b:v", vb,
             "-pix_fmt", "yuv420p"],
        )
    else:
        encoders = (
            ["-c:v", "h264_nvenc", "-preset", "p6", "-rc", "vbr", "-cq", "23", "-b:v", "0",
             "-pix_fmt", "yuv420p"],
            ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p"],
        )
    ba = f"{min(max(abr, 96_000), 320_000) // 1000}k" if abr else "192k"
    if encoder == "gpu":  # 只留 NVENC / 只留 x264(選 CPU 時不偷跑 GPU)
        encoders = encoders[:1]
    elif encoder == "cpu":
        encoders = encoders[1:]
    th = ["-threads", str(threads)] if threads > 0 else []
    for enc in encoders:
        r = _run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                  "-i", str(src), "-filter_complex", fc, *maps, *enc,
                  "-c:a", "aac", "-b:a", ba, *th, str(dst)])
        if r.returncode == 0:
            return True
    return False


def _first_bad_frame(src: Path, dst: Path, cut: float) -> tuple[int, float]:
    """逐幀 filter 差分:輸出第 i 幀 vs 源在 pts=cut+i 處的幀.

    兩邊都按「源 pts 相對時間」取幀(輸出正是 trim 同軸产物),源 pts 再髒也同軸,
    不需推算被切掉的幀數(源自帶跳幀會讓推算騙人,Schoolgirl 案)。
    內容正確 → 從第 0 幀起 YAVG≈0 (sim≈1);開頭錯(切點偏/凍格) → 第 0 幀就崩。
    容忍壞幀(源自帶損壞處),回傳 (最早連續 6 幀 sim<0.5 的幀號, sim)。
    """
    win = 6.5  # 檢查輸出開頭 6.5 秒
    r = _run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
              "-i", str(src), "-i", str(dst),
              "-filter_complex",
              f"[0:v]trim=start={cut:.6f}:duration={win},setpts=N/(25*TB)[a];"
              f"[1:v]setpts=N/(25*TB),trim=duration={win}[b];"
              "[a][b]blend=all_mode=difference,signalstats,"
              "metadata=print:key=lavfi.signalstats.YAVG:file=-[diff]",
              "-map", "[diff]", "-f", "null", "-"])
    diffs = []
    for line in r.stdout.splitlines():
        m = re.search(r"YAVG=([0-9.]+)", line)
        if m:
            diffs.append(float(m.group(1)))
    if len(diffs) < 3:
        return 0, -1.0
    sim = [1.0 - d / 110.0 for d in diffs]  # YAVG 0=同幀, 255=全黑差
    for i in range(len(sim) - 5):
        if all(s < 0.5 for s in sim[i:i + 6]):
            return i, sim[i]
    return len(sim), max(sim[:10])


def _span(path: Path) -> float:
    """視頻包實際時間跨度(demux only).VFR 源的 stream duration 元數據不可信."""
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams", "v:0",
              "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)])
    vals = []
    for line in r.stdout.splitlines():
        try:
            vals.append(float(line))
        except ValueError:
            pass
    return max(vals) - min(vals) if len(vals) > 1 else 0.0


def _head_gap(path: Path) -> float:
    """前 5 秒視頻相鄰 pts 的最大間隔;>0.5s 即開頭有凍格空洞."""
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams", "v:0",
              "-show_entries", "packet=pts_time", "-of", "csv=p=0",
              "-read_intervals", "%+5", str(path)])
    vals = []
    for line in r.stdout.splitlines():
        try:
            vals.append(float(line))
        except ValueError:
            pass
    vals.sort()
    return max((b - a for a, b in zip(vals, vals[1:])), default=0.0)


def _decode_errors(path: Path, from_ts: float = 0.0, dur: float = 120.0) -> int:
    """解碼抽樣,回傳錯誤行數(VFR 原檔常自帶重複 DTS,要用基準比較)."""
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error"]
    if from_ts:
        args += ["-ss", f"{from_ts:.6f}"]
    args += ["-t", str(dur), "-i", str(path), "-f", "null", "-"]
    r = _run(args)
    return len(r.stderr.strip().splitlines()) if r.stderr.strip() else 0


def _nframes(path: Path) -> int:
    """視頻解碼實測幀數(VFR 源的 duration/pts 跨度都不準,幀數才是硬指標)."""
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams", "v:0",
              "-count_frames", "-show_entries", "stream=nb_read_frames",
              "-of", "csv=p=0", str(path)])
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def _format_dur(path: Path) -> float:
    r = _run(["ffprobe", "-hide_banner", "-loglevel", "error",
              "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def verify_output(src: Path, dst: Path, cut: float, baseline: int) -> bool:
    """驗證輸出.

    - 開頭前 5s 無 >0.5s 空洞(凍格)
    - 解碼錯誤 ≤ 原檔基準(VFR 源常自帶重複 DTS,不能要求零錯誤)
    - 總時長 ≈ 原檔-切點(視頻參數中途變化的檔案曾整段時間戳重疊被丟幀)
    - 開頭 6.5 秒與源檔切點處逐幀一致(幀級內容驗證,不受源 pts 膨脹/跳幀干擾)
    """
    if _head_gap(dst) > 0.5:
        return False
    if _decode_errors(dst, 0.0) > baseline:
        return False
    sd, dd = _format_dur(src), _format_dur(dst)
    if sd and dd and abs(dd - (sd - cut)) > 1.5:
        return False
    bad, _ = _first_bad_frame(src, dst, cut)
    return bad >= 25  # 差分窗 6.5s×25fps≈162 幀;前 25 幀(1s)內沒有連貫崩壞即通過


def process_one(src: Path, status, encoder: str = "auto", threads: int = 0,
                info: dict | None = None) -> str:
    """處理單檔;回傳結果描述.status(msg) 更新 UI."""
    cut = detect_intro_cut(src)
    if cut is None:
        return "未發現片頭,保留"

    baseline = _decode_errors(src, cut)  # 原檔自帶的解碼錯誤基準
    base = src.parent
    cut_dir, orig_dir = base / "cut", base / "original"
    cut_dir.mkdir(exist_ok=True)

    def free_name(stem_suffix: str) -> Path:
        p = cut_dir / stem_suffix
        return p if not p.exists() else cut_dir / (Path(stem_suffix).stem + f"_{cut:.2f}" + Path(stem_suffix).suffix)

    status(f"片頭 {cut:.2f}s,切點後重編…")
    cut_eff = effective_cut(src, cut)  # 實際下刀點:切換點+1幀,去掉 logo 尾幀
    dst = None
    for cand, m in ((free_name(src.name), "mp4"), (free_name(src.stem + ".mkv"), "mkv")):
        if cut_reencode(src, cand, cut_eff, encoder, threads) and verify_output(src, cand, cut_eff, baseline):
            dst = cand
            break
        cand.unlink(missing_ok=True)
    if dst is None:
        return "錯誤:切割失敗(重編驗證未過)"

    orig_dir.mkdir(exist_ok=True)
    if info is not None:
        info["dst"] = str(dst)
    orig = orig_dir / src.name
    if orig.exists():
        orig = orig_dir / (src.stem + "_orig" + src.suffix)
    os.replace(src, orig)
    return f"已切 {cut_eff:.2f}s → cut/,原檔 → original/"


# 執行緒選項按本機邏輯核心數動態生成(自動=不給 -threads,ffmpeg 自行吃滿)
NCPU = os.cpu_count() or 4
THR_NUMS = sorted({n for n in (2, 4, 8, 16, 32, 64) if n <= NCPU} | {NCPU})
THR_MAP = {f"自動({NCPU}核)": 0, f"Auto ({NCPU})": 0} | {str(n): n for n in THR_NUMS}

UI = {
    "zh": {
        "title": "PhCut — PornHub 片頭切割",
        "hint": "↓  把影片檔案或資料夾拖進來  ↓\n\n有片頭自動切、沒片頭不動",
        "add": "加入檔案", "open": "開啟輸出資料夾", "clear": "清空清單",
        "re": "重切", "del": "刪除", "queue": "排隊中…", "lang_btn": "English",
        "file": "檔案", "cut": "片頭", "stat": "狀態", "time": "耗時", "act": "動作",
        "open_f": "開啟", "noout": "找不到輸出檔",
        "prog": "處理中 {}/{}", "donet": "完成 {}/{}",
        "enc_lbl": "編碼:", "thr_lbl": "執行緒:",
        "enc_vals": ["自動(GPU優先)", "GPU (NVENC)", "CPU (x264)"],
        "thr_vals": [f"自動({NCPU}核)"] + [str(n) for n in THR_NUMS],
        "browse": "選擇影片", "vids": "影片", "all": "所有檔案",
    },
    "en": {
        "title": "PhCut — PornHub Intro Cutter",
        "hint": "↓  Drop video files or folders here  ↓\n\nAuto-cuts intros, keeps files without one",
        "add": "Add Files", "open": "Open Output Folder", "clear": "Clear List",
        "re": "Recut", "del": "Delete", "queue": "Queued…", "lang_btn": "中文",
        "file": "File", "cut": "Intro", "stat": "Status", "time": "Time", "act": "Actions",
        "open_f": "Open", "noout": "Output file not found",
        "prog": "Processing {}/{}", "donet": "Done {}/{}",
        "enc_lbl": "Encoder:", "thr_lbl": "Threads:",
        "enc_vals": ["Auto (GPU first)", "GPU (NVENC)", "CPU (x264)"],
        "thr_vals": [f"Auto ({NCPU})"] + [str(n) for n in THR_NUMS],
        "browse": "Select videos", "vids": "Videos", "all": "All files",
    },
}
ENC_MAP = {"自動(GPU優先)": "auto", "GPU (NVENC)": "gpu", "CPU (x264)": "cpu",
           "Auto (GPU first)": "auto"}
# 後端訊息(中文)→ 顯示語言
MSG_EN = {"未發現片頭,保留": "No intro, kept", "非影片,跳過": "Not a video, skipped",
          "錯誤:切割失敗(重編驗證未過)": "Error: cut failed verification",
          "處理中,請等待…": "Busy, please wait…", "完成": "Done",
          "未找到影片檔": "No videos found"}


def _make_icon(win) -> None:
    """視窗圖示:橘底黑字 PH(Pornhub 官方配色).每個尺寸以 8x 繪製後硬邊化.

    iconbitmap 只給 Tk 一個 handle,標題列由 Windows 自行縮放會糊;
    補一層 WM_SETICON,用 LoadImage 載入系統實際要求的像素尺寸
    (SM_CXSMICON,含 DPI 縮放),標題列/工作列都拿原生清晰版本.
    無 Pillow 時靜默跳過."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return
    p = Path(tempfile.gettempdir()) / "phcut_hd3.ico"
    if not p.exists():
        sizes = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256)]

        def _render(s: int) -> Image.Image:
            """s px 的 PH 圖示:8x 繪製後 BOX 降取樣,alpha 硬邊化.
            小尺寸(<=48)避免 LANCZOS 的柔邊,放大看是銳利像素而非糊邊.
            配色照 Pornhub 官方:橘底黑字."""
            S = s * 8
            base = Image.new("L", (S, S), 0)
            d = ImageDraw.Draw(base)
            m = S // 50
            d.rounded_rectangle([m, m, S - m, S - m], radius=S * 19 // 100, fill=255)
            try:
                f = ImageFont.truetype("arialbd.ttf", int(S * 0.62))
            except OSError:
                f = ImageFont.load_default()
            x0, y0, x1, y1 = d.textbbox((0, 0), "PH", font=f)
            txt = Image.new("L", (S, S), 0)
            ImageDraw.Draw(txt).text(((S - x1 + x0) // 2 - x0, (S - y1 + y0) // 2 - y0),
                                     "PH", font=f, fill=255)
            small = base.resize((s, s), Image.BOX if s <= 48 else Image.LANCZOS)
            tsmall = txt.resize((s, s), Image.BOX if s <= 48 else Image.LANCZOS)
            out = Image.new("RGBA", (s, s), (0, 0, 0, 0))
            px = out.load()
            lo, hi = (115, 140) if s <= 48 else (89, 191)  # 硬邊閾值 / 正常漸變
            for y in range(s):
                for x in range(s):
                    a = small.getpixel((x, y))
                    if a <= lo:
                        continue
                    alpha = 255 if a >= hi else int(255 * (a - lo) / (hi - lo))
                    col = (15, 15, 15) if tsmall.getpixel((x, y)) > 96 else (255, 144, 0)
                    px[x, y] = col + (alpha,)
            return out

        imgs = [_render(s) for s, _ in sizes]
        imgs[-1].save(p, format="ICO", sizes=sizes, append_images=imgs[:-1])
    try:
        win.iconbitmap(str(p))
    except Exception:  # noqa: BLE001
        pass

    def apply() -> None:
        try:  # 標題列小圖示必須是物理像素尺寸,向 LoadImage 要對的大小
            import ctypes
            u = ctypes.windll.user32
            u.LoadImageW.restype = ctypes.c_void_p
            u.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            u.SendMessageW.restype = ctypes.c_void_p
            u.SendMessageW.argtypes = [ctypes.c_void_p] * 4
            LR = 0x0010 | 0x8000  # LR_LOADFROMFILE | LR_SHARED
            hwnd = u.GetAncestor(win.winfo_id(), 2) or win.winfo_id()  # GA_ROOT
            small = u.GetSystemMetrics(49) or 16  # SM_CXSMICON(已含 DPI)
            bigsz = u.GetSystemMetrics(11) or 32
            hs = u.LoadImageW(None, str(p), 1, small, small, LR)  # IMAGE_ICON
            hb = u.LoadImageW(None, str(p), 1, bigsz, bigsz, LR)
            if hs:
                u.SendMessageW(hwnd, 0x0033, 0, hs)  # WM_SETICON / ICON_SMALL
            if hb:
                u.SendMessageW(hwnd, 0x0033, 1, hb)  # WM_SETICON / ICON_BIG
        except Exception:  # noqa: BLE001
            pass

    win.after(150, apply)


class App(ctk.CTk, TkinterDnD.DnDWrapper):
    OK_C, SKIP_C, ERR_C = "#3fb950", "#8b949e", "#f85149"
    DIM = ("#6b7280", "#9ca3af")

    def __init__(self):
        super().__init__()
        self.TkdndVersion = TkinterDnD._require(self)  # tkdnd 掛到 CTk 視窗
        self.lang = "zh"
        self.geometry("880x360")
        self.minsize(760, 420)
        self.enc_mode, self.thread_n = "auto", 0
        self.var_enc, self.var_thr = StringVar(self), StringVar(self)
        self.queue: queue.Queue = queue.Queue()
        self.busy = False
        self.rows: dict[str, dict] = {}
        self.total = self.done_n = 0
        self.out_dir: Path | None = None

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=14, pady=(12, 0))
        # logo 只放標題列/工作列(視窗內不再重複);右側控制由右向左 pack:語言 / 執行緒 / 編碼
        self.btn_lang = ctk.CTkButton(top, width=64, height=26, fg_color="transparent",
                                      border_width=1, command=self.toggle_lang)
        self.btn_lang.pack(side="right")
        self.menu_thr = ctk.CTkOptionMenu(top, width=76, height=26, variable=self.var_thr, values=[])
        self.menu_thr.pack(side="right", padx=(0, 12))
        self.thr_lbl = ctk.CTkLabel(top, text_color=self.DIM)
        self.thr_lbl.pack(side="right", padx=(4, 3))
        self.menu_enc = ctk.CTkOptionMenu(top, width=124, height=26, variable=self.var_enc, values=[])
        self.menu_enc.pack(side="right", padx=(0, 12))
        self.enc_lbl = ctk.CTkLabel(top, text_color=self.DIM)
        self.enc_lbl.pack(side="right", padx=(4, 3))
        self.var_enc.trace_add("write", lambda *_: setattr(self, "enc_mode",
                                                           ENC_MAP[self.var_enc.get()]))
        self.var_thr.trace_add("write", lambda *_: setattr(self, "thread_n",
                                                           THR_MAP[self.var_thr.get()]))

        # 欄位式表格的表頭(欄寬與每列 grid 一致,見 add_row)
        hdr = ctk.CTkFrame(self, fg_color="transparent")
        hdr.pack(fill="x", padx=18, pady=(10, 0))
        self.hlbl = {}
        for col, key, anc, w in ((1, "file", "w", 296), (2, "cut", "e", 64),
                                 (3, "stat", "w", 216), (4, "time", "e", 56),
                                 (5, "act", "w", 176)):
            lbl = ctk.CTkLabel(hdr, text="", anchor=anc, width=w, text_color=self.DIM,
                               font=ctk.CTkFont(size=11))
            lbl.grid(row=0, column=col, padx=(2 if col < 5 else 6, 2))
            self.hlbl[key] = lbl

        # 拖放區:提示與清單同位互斥切換(一般 frame 置中可靠,
        # scrollable frame 內置中會因內框只按內容撐高而跑到左上角)
        self.zone = ctk.CTkFrame(self)
        self.zone.pack(fill="both", expand=True, padx=14, pady=(10, 6))
        self.hint = ctk.CTkLabel(self.zone, justify="center", text_color=self.DIM,
                                 font=ctk.CTkFont(size=22))
        self.list_frame = ctk.CTkScrollableFrame(self.zone, fg_color="transparent")
        self._show_hint()

        mid = ctk.CTkFrame(self, fg_color="transparent")
        mid.pack(fill="x", padx=16)
        self.pbar = ctk.CTkProgressBar(mid)
        self.pbar.set(0)
        self.pbar.pack(side="left", fill="x", expand=True, padx=(0, 10), pady=4)
        self.count_lbl = ctk.CTkLabel(mid, text="", width=110)
        self.count_lbl.pack(side="right", pady=4)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=14, pady=(4, 12))
        self.btn_add = ctk.CTkButton(bar, width=96, command=self.on_browse)
        self.btn_add.pack(side="left")
        self.btn_out = ctk.CTkButton(bar, width=128, state="disabled", command=self.open_out)
        self.btn_out.pack(side="left", padx=8)
        self.btn_clear = ctk.CTkButton(bar, width=88, fg_color="transparent",
                                       border_width=1, command=self.clear_rows)
        self.btn_clear.pack(side="left")
        self.statusbar = ctk.CTkLabel(bar, text="", anchor="w", text_color=self.DIM)
        self.statusbar.pack(side="left", fill="x", expand=True, padx=(12, 0))

        self._apply_lang()
        _make_icon(self)  # 標題列/工作列圖示:橘底黑字 PH
        self.drop_target_register(DND_FILES)
        self.dnd_bind("<<Drop>>", lambda e: self.add_files(self.tk.splitlist(e.data)))
        self.after(100, self.pump)

    def _show_hint(self) -> None:
        self.list_frame.pack_forget()
        self.hint.pack(expand=True)

    def _hide_hint(self) -> None:
        self.hint.pack_forget()
        self.list_frame.pack(fill="both", expand=True)

    # ---------- 語言 ----------
    def toggle_lang(self) -> None:
        self.lang = "en" if self.lang == "zh" else "zh"
        self._apply_lang()

    def _apply_lang(self) -> None:
        u = UI[self.lang]
        self.title(u["title"])
        self.hint.configure(text=u["hint"])
        self.btn_add.configure(text=u["add"])
        self.btn_out.configure(text=u["open"])
        self.btn_clear.configure(text=u["clear"])
        self.btn_lang.configure(text=u["lang_btn"])
        self.enc_lbl.configure(text=u["enc_lbl"])
        self.thr_lbl.configure(text=u["thr_lbl"])
        self.menu_enc.configure(values=u["enc_vals"])
        self.var_enc.set(u["enc_vals"][("auto", "gpu", "cpu").index(self.enc_mode)])
        self.menu_thr.configure(values=u["thr_vals"])
        self.var_thr.set(str(self.thread_n) if self.thread_n else u["thr_vals"][0])
        for row in self.rows.values():
            row["btn_re"].configure(text=u["re"])
            row["btn_del"].configure(text=u["del"])
            row["status"].configure(text=self.tr(row.get("res", u["queue"])))

    def tr(self, msg: str) -> str:
        """後端訊息(固定中文)換算成目前顯示語言."""
        if not msg or self.lang == "zh":
            return msg
        if msg.startswith("已切 "):
            return ("Cut " + msg[3:].replace("s → cut/,原檔 → original/",
                                             "s → cut/ (original → original/)"))
        if msg.startswith("片頭 "):
            return "Intro " + msg[3:].replace("s,切點後重編…", "s, re-encoding…")
        if msg.startswith("錯誤:"):
            return "Error:" + msg[3:]
        if msg.startswith("找不到原檔:"):
            return "Original not found: " + msg[6:]
        return MSG_EN.get(msg, msg)

    # ---------- 輸入 ----------
    def on_browse(self):
        u = UI[self.lang]
        files = filedialog.askopenfilenames(
            title=u["browse"], parent=self,
            filetypes=[(u["vids"], " ".join("*" + e for e in sorted(VIDEO_EXTS))),
                       (u["all"], "*.*")])
        if files:
            self.add_files(files)

    def add_files(self, raw) -> None:
        if self.busy:
            self.set_status("處理中,請等待…")
            return
        videos: list[Path] = []
        for s in raw:
            p = Path(s)
            if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
                videos.append(p)
            elif p.is_dir():
                videos += sorted(v for v in p.rglob("*")
                                 if v.is_file() and v.suffix.lower() in VIDEO_EXTS)
        if not videos:
            self.set_status("未找到影片檔")
            return
        self._start_batch(videos)

    def _start_batch(self, videos: list[Path]) -> None:
        self.total, self.done_n = len(videos), 0
        self.pbar.set(0)
        self.count_lbl.configure(text=f"0/{self.total}")
        self.busy = True
        self.btn_out.configure(state="disabled")
        threading.Thread(target=self.worker, args=(videos,), daemon=True).start()

    def worker(self, videos: list[Path]) -> None:
        for v in videos:
            self.queue.put(("add", str(v)))
            t0 = time.monotonic()
            info: dict = {}
            try:
                if not probe_video(v):
                    res = "非影片,跳過"
                else:
                    res = process_one(v, lambda m, p=str(v): self.queue.put(("status", p, m)),
                                      self.enc_mode, self.thread_n, info)
            except Exception as e:  # noqa: BLE001
                res = f"錯誤:{e}"
            self.queue.put(("done", str(v), res, round(time.monotonic() - t0, 1),
                            info.get("dst")))
        self.queue.put(("idle",))

    # ---------- 清單列 ----------
    def add_row(self, path: str) -> None:
        self.del_row(path)
        u = UI[self.lang]
        f = ctk.CTkFrame(self.list_frame, corner_radius=8)
        f.pack(fill="x", pady=3, padx=2)
        # 按鈕先 pack 佔住右側;文字用 wraplength 換行,不會把按鈕挤出視窗
        btn_del = ctk.CTkButton(f, text=u["del"], width=52, height=24, corner_radius=6,
                                fg_color="#8e4440", hover_color="#a4524c", font=ctk.CTkFont(size=12),
                                command=lambda p=path: self.del_row(p))
        btn_del.pack(side="right", padx=(2, 6), pady=6)
        btn_re = ctk.CTkButton(f, text=u["re"], width=52, height=24, corner_radius=6,
                               font=ctk.CTkFont(size=12),
                               command=lambda p=path: self.reprocess(p))
        btn_re.pack(side="right", padx=2, pady=6)
        ctk.CTkLabel(f, text=Path(path).name, width=370, anchor="w", justify="left",
                     wraplength=356, font=ctk.CTkFont(size=13)).pack(side="left", padx=(10, 4), pady=9)
        st = ctk.CTkLabel(f, text=u["queue"], width=280, anchor="w", justify="left",
                          wraplength=268, text_color=self.DIM, font=ctk.CTkFont(size=12))
        st.pack(side="left", padx=4, pady=9)
        self.rows[path] = {"frame": f, "status": st, "btn_re": btn_re, "btn_del": btn_del}
        self._hide_hint()

    def del_row(self, path: str) -> None:
        row = self.rows.pop(path, None)
        if row:
            row["frame"].destroy()
        if not self.rows:
            self._show_hint()

    def reprocess(self, path: str) -> None:
        if self.busy:
            self.set_status("處理中,請等待…")
            return
        self.del_row(path)
        p = Path(path)
        if not p.exists():  # 原檔已移動:改從 original/ 找回
            od = p.parent / "original"
            cand = od / p.name
            if not cand.exists():
                cand = next((q for q in od.glob(p.stem + "*")
                             if q.suffix.lower() in VIDEO_EXTS), None)
            if cand is None:
                self.set_status(f"找不到原檔:{p.name}")
                return
            p = cand
        self._start_batch([p])

    def clear_rows(self) -> None:
        if self.busy:
            self.set_status("處理中,請等待…")
            return
        for path in list(self.rows):
            self.del_row(path)
        self.pbar.set(0)
        self.count_lbl.configure(text="")
        self.out_dir = None
        self.btn_out.configure(state="disabled")
        self.set_status("")

    def open_out(self) -> None:
        if self.out_dir and self.out_dir.exists():
            os.startfile(self.out_dir)  # noqa: S606

    # ---------- 事件迴圈 ----------
    def pump(self) -> None:
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "add":
                    self.add_row(item[1])
                elif kind == "status":
                    _, path, msg = item
                    row = self.rows.get(path)
                    if row:
                        row["res"] = msg
                        row["status"].configure(text=self.tr(msg))
                elif kind == "done":
                    _, path, res = item
                    row = self.rows.get(path)
                    if row:
                        if res.startswith("已切"):
                            color = self.OK_C
                        elif "跳過" in res or "保留" in res:
                            color = self.SKIP_C
                        else:
                            color = self.ERR_C
                        row["res"] = res
                        row["status"].configure(text=self.tr(res), text_color=color)
                    if res.startswith("已切"):
                        self.out_dir = Path(path).parent / "cut"
                    self.done_n += 1
                    if self.total:
                        self.pbar.set(self.done_n / self.total)
                        self.count_lbl.configure(text=f"{self.done_n}/{self.total}")
                elif kind == "idle":
                    self.busy = False
                    self.set_status("完成")
                    self.btn_out.configure(
                        state="normal" if self.out_dir and self.out_dir.exists() else "disabled")
        except queue.Empty:
            pass
        self.after(100, self.pump)

    def set_status(self, msg: str) -> None:
        self.statusbar.configure(text=self.tr(msg))


def main():
    ctk.set_appearance_mode("system")  # 跟隨 Windows 深/淺色設定
    App().mainloop()


if __name__ == "__main__":
    main()
