#!/usr/bin/env python3
"""H3-Context-IR 简报格式校验器.

规则从 MiniMax 官方的两份写作指南 + 四组官方实际 IR 输出独立推导而来。
冲突时以官方实际输出为准 —— 数值型的"句数/词数"约束官方自己也会超，
因此 ERROR 只留给结构性错误，数值区间一律 WARN。

验证状态：4/4 推导用官方输出 + 12/12 新鲜官方输出 + 35/35 变异测试。

用法:
    python3 validate.py --self-test              # 四组官方 IR 输出必须 100% 通过
    python3 validate.py brief.txt --mode T2VA --duration 10
    python3 validate.py brief.txt --mode Ref2VA --duration 5 --videos 1 --audios 1

严重级别:
    ERROR — 违反官方明文规则,判失败
    WARN  — 经验区间之外,不判失败(词数等,见 RULES-DERIVED §9 L1)
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from dataclasses import dataclass, field

BASE_SECTIONS = ["integrated_multimodal_description", "overall_soundscape",
                 "non_diegetic_music"]
REF_SECTIONS = ["subject_definitions", "summary", "retention_analysis",
                "detailed_description", "overall_soundscape", "non_diegetic_music"]

BASE_MODES = {"T2VA", "I2VA", "L2VA", "FL2VA"}
ALL_MODES = BASE_MODES | {"Ref2VA"}
ALIGNED_MODES = {"I2VA", "L2VA", "FL2VA"}          # K1-K3

# C1 — 运镜封闭词表
CAMERA_TERMS = [
    "zoom in", "zoom out", "push in", "pull out", "pan left", "pan right",
    "truck left", "truck right", "tilt up", "tilt down", "pedestal up",
    "pedestal down", "arc shot", "tracking shot", "static shot",
    "shake slightly", "shake strongly", "pov", "roll clockwise",
    "roll counterclockwise",
]
# C1 — 表外的常见运镜说法,出现即报错
CAMERA_OUT_OF_VOCAB = [
    "dolly", "crane shot", "cranes up", "cranes down", "steadicam", "handheld",
    "hand-held", "gimbal", "whip pan", "jib", "drone shot", "aerial shot",
    "dutch angle", "dutch tilt", "orbit around", "orbits around", "zolly",
    "snap zoom", "crash zoom", "swish pan",
]

# T6 — 切镜动词封闭集
CUT_VERBS = [
    "the camera cuts to", "the shot cuts to", "the shot transitions to",
    "the shot changes to", "the shot switches to",
]
# T7 — 仅在用户明确要求时使用
OPTIONAL_TRANSITIONS = ["cross-dissolve", "cross dissolve", "fade to", "wipe to"]

# R10 — 六个合法任务类型
TASK_TYPES = {"keyframe completion", "reference generation", "video editing",
              "video continuation", "audio reuse", "audio reference"}

# R17 / R18 — 两套 retention 档位,不通用
VISUAL_RETENTION = {"fully_preserved", "partially_preserved",
                    "attribute_transfer", "weak_reference"}
AUDIO_RETENTION = {"fully_copy", "partially_copy", "reference", "weak_reference"}

# K1-K3 — 对齐行,逐字匹配
ALIGN_I2VA = re.compile(
    r"^For the target video, at 0\.00 seconds into the target video, "
    r"<Picture 1> \(from \[Shot 1\]\) is fully referenced\.$")
ALIGN_FL2VA = re.compile(
    r"^How the reference pictures align with the target video — "
    r"Picture 1 \(from Shot 1\) aligns with the 0\.00-second mark of the target video; "
    r"Picture 2 \(from Shot (\d+)\) aligns with the (\d+\.\d{2})-second mark "
    r"of the target video\.$")
ALIGN_L2VA = re.compile(
    r"^How the reference pictures align with the target video — "
    r"<Picture 1> \(from \[Shot (\d+)\]\) aligns with the (\d+\.\d{2})-second mark "
    r"of the target video\.$")

# L1 — 主描述词数经验区间(WARN only)
WORD_HINTS = {"T2VA": (180, 320), "I2VA": (220, 580), "L2VA": (220, 580),
              "FL2VA": (220, 580), "Ref2VA": (200, 520)}


@dataclass
class Finding:
    rule: str
    severity: str          # ERROR | WARN
    message: str


@dataclass
class Report:
    mode: str
    duration: float
    findings: list[Finding] = field(default_factory=list)

    def err(self, rule, msg):
        self.findings.append(Finding(rule, "ERROR", msg))

    def warn(self, rule, msg):
        self.findings.append(Finding(rule, "WARN", msg))

    @property
    def errors(self):
        return [f for f in self.findings if f.severity == "ERROR"]

    @property
    def warnings(self):
        return [f for f in self.findings if f.severity == "WARN"]

    @property
    def ok(self):
        return not self.errors


def _words(s: str) -> int:
    return len(re.findall(r"[A-Za-z0-9'’-]+", s))


def _sentences(s: str) -> int:
    s = s.strip()
    if not s or s == "N/A":
        return 0
    return len([x for x in re.split(r"(?<=[.!?])\s+", s) if x.strip()])


def _split_sections(text: str, names: list[str]):
    """返回 (有序段字典, 匹配对象列表). 兼容 `name: body` 与 `name:\\nbody`."""
    pat = re.compile(r"^(" + "|".join(names) + r"):[ \t]*", re.M)
    hits = list(pat.finditer(text))
    out = {}
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(text)
        out[m.group(1)] = text[m.end():end].strip()
    return out, hits


def validate(text: str, mode: str, duration: float, *, pictures: int = 0,
             videos: int = 0, audios: int = 0,
             allow_transitions: bool = False) -> Report:
    if mode not in ALL_MODES:
        raise ValueError(f"unknown mode {mode!r}; expected one of {sorted(ALL_MODES)}")
    rep = Report(mode, duration)
    is_ref = mode == "Ref2VA"
    names = REF_SECTIONS if is_ref else BASE_SECTIONS
    main_name = "detailed_description" if is_ref else "integrated_multimodal_description"

    # ---------- S6 裸文本 ----------
    if "```" in text:
        rep.err("S6", "Output contains a Markdown code fence")
    stripped = text.strip()
    # 末尾一个换行是正常的文本文件收尾，不算问题；只有前导空白或多余空行才提示
    if text[:1].isspace() or text.endswith("\n\n"):
        rep.warn("S6", "Extra whitespace at the start or end")
    first_line = stripped.split("\n", 1)[0] if stripped else ""
    starts_ok = (first_line.startswith(tuple(n + ":" for n in names))
                 or first_line.startswith(("For the target video,",
                                           "How the reference pictures align")))
    if not starts_ok:
        rep.err("S6", f"Expected a section heading or alignment statement on the first line, got {first_line[:70]!r}")

    # ---------- S1/S2 段名与顺序 ----------
    secs, hits = _split_sections(stripped, names)
    missing = [n for n in names if n not in secs]
    if missing:
        rep.err("S1" if not is_ref else "S2", f"Missing sections: {missing}")
    if list(secs) != [n for n in names if n in secs]:
        rep.err("S1" if not is_ref else "S2", f"Incorrect section order: {list(secs)}")
    other = REF_SECTIONS if not is_ref else BASE_SECTIONS
    for n in other:
        if n not in names and re.search(rf"^{n}:", stripped, re.M):
            rep.err("S1", f"Section {n} belongs to a different template")

    # ---------- S3/S4 段名与正文是否同行 ----------
    # 官方两种都出过：A1/A2/A4 三段式同行，B6 三段式换行；A3 六段式换行。
    # 系统本身对此不敏感，因此只作 WARN，不判失败。
    for m in hits:
        inline = stripped[m.end():m.end() + 1] != "\n"
        if is_ref and inline:
            rep.warn("S4", f"In the six-section template, the body of {m.group(1)} usually starts on a new line")
        if not is_ref and not inline:
            rep.warn("S3", f"In the three-section template, the body of {m.group(1)} usually starts on the heading line")

    # ---------- S5 段间分隔 ----------
    for i, m in enumerate(hits):
        if i == 0:
            continue
        pre = stripped[:m.start()]
        if is_ref and not pre.endswith("\n\n"):
            rep.err("S5", f"Insert a blank line before {m.group(1)} in the six-section template")

    # ---------- K1-K5 对齐行 ----------
    if mode in ALIGNED_MODES:
        pats = {"I2VA": ALIGN_I2VA, "FL2VA": ALIGN_FL2VA, "L2VA": ALIGN_L2VA}
        m = pats[mode].match(first_line)
        if not m:
            rep.err("K1/K2/K3", f"Invalid {mode} alignment statement: {first_line[:110]!r}")
        elif mode in ("FL2VA", "L2VA"):
            s_ss = float(m.group(2))
            if abs(s_ss - duration) > 0.005:
                rep.err("K4", f"Alignment time {m.group(2)} does not match the requested duration of {duration}s")
        rest = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        if not rest.startswith("\n"):
            rep.err("K1/K2/K3", "Insert a blank line immediately after the alignment statement")
    else:
        if first_line.startswith(("For the target video,",
                                  "How the reference pictures align")):
            rep.err("K5", f"Omit the alignment statement in {mode} mode")

    main = secs.get(main_name, "")

    # ---------- R23 六段式风格句位置 ----------
    if is_ref and main:
        head = main.split("[Shot 1]")[0].strip()
        if "[Shot 1]" not in main:
            rep.err("T5", "Missing [Shot 1] in detailed_description")
        elif not head:
            rep.err("R23", "Place the style statement before [Shot 1] in the six-section template")

    # ---------- T1-T6 分镜与时间戳 ----------
    shot_iter = list(re.finditer(r"\[Shot (\d+)\]", main))
    nums = [int(m.group(1)) for m in shot_iter]
    if not nums:
        rep.err("T5", f"Missing [Shot N] markers in {main_name}")
    else:
        if nums[0] != 1:
            rep.err("T5", f"Expected [Shot 1] first, got [Shot {nums[0]}]")
        uniq = sorted(set(nums))
        if uniq != list(range(1, len(uniq) + 1)):
            rep.err("T5", f"Shot numbers must be consecutive: {uniq}")

    ts_secs = []
    seen_shots = set()
    for m in shot_iter:
        tail = main[m.end():m.end() + 200]
        n = int(m.group(1))
        first_mention = n not in seen_shots
        seen_shots.add(n)
        tm = re.match(r"\s*At (\d{2}):(\d{2})\.(\d{3}),", tail)
        if n == 1:
            if tm:
                rep.err("T1", "Omit the timestamp for [Shot 1]")
            continue
        if not tm:
            # 只有首次出现的镜头需要时间戳（后文回指不算）
            if first_mention:
                rep.err("T2", f"[Shot {n}] is missing an At MM:SS.mmm, timestamp")
            continue
        t = int(tm.group(1)) * 60 + int(tm.group(2)) + int(tm.group(3)) / 1000
        ts_secs.append((n, t))
        if t >= duration:
            rep.err("T4", f"[Shot {n}] timestamp {t:.3f}s must be earlier than the target duration of {duration}s")
        after = tail[tm.end():].lstrip()
        if not any(after.lower().startswith(v.split("the ", 1)[1])
                   or after.lower().startswith(v) for v in CUT_VERBS):
            joined = after[:60]
            if not any(v in tail.lower() for v in CUT_VERBS):
                rep.err("T6", f"[Shot {n}] requires a supported cut verb: {joined!r}")

    for (na, ta), (nb, tb) in zip(ts_secs, ts_secs[1:]):
        if tb <= ta:
            rep.err("T3", f"Timestamps must increase: [Shot {na}]={ta:.3f}, [Shot {nb}]={tb:.3f}")

    # ---------- T7 转场 ----------
    if not allow_transitions:
        for t in OPTIONAL_TRANSITIONS:
            if t in text.lower():
                rep.warn("T7", f"Use {t!r} only when explicitly requested")

    # ---------- C1 运镜词表 ----------
    for bad in CAMERA_OUT_OF_VOCAB:
        if re.search(r"\b" + re.escape(bad), text, re.I):
            rep.err("C1", f"Camera term {bad!r} is outside the permitted vocabulary")

    # ---------- D5 台词标签 ----------
    if text.count("<d>") != text.count("</d>"):
        rep.err("D5", f"Unbalanced <d> tags: {text.count('<d>')} opening and {text.count('</d>')} closing")
    for body in re.findall(r"<d>(.*?)</d>", text, re.S):
        if not re.match(r"\[[^\]]+\]\s", body):
            rep.err("D5", f"Missing [Language] tag inside <d>: {body[:50]!r}")

    # ---------- L2/L3 声音两段 ----------
    for sec, lo, hi, rule in (("overall_soundscape", 1, 4, "L2"),
                              ("non_diegetic_music", 1, 3, "L3")):
        body = secs.get(sec, "")
        if body.strip() == "N/A":
            continue
        n = _sentences(body)
        if not (lo <= n <= hi):
            # 指南写的是 1-4 / 1-3，但官方 B5/C2 的 overall_soundscape 实测 5 句。
            # 按"官方输出 > 指南文字"的优先级，降级为 WARN。
            rep.warn(rule, f"{sec} has {n} sentences, outside the suggested range of {lo}-{hi}")
    nds = secs.get("non_diegetic_music", "")
    if nds and nds.strip() != "N/A":
        for w in ("melancholic", "hopeful", "uplifting", "emotional", "nostalgic",
                  "tense atmosphere", "sense of wonder", "feeling of"):
            if w in nds.lower():
                rep.warn("L3", f"non_diegetic_music contains an abstract mood term: {w!r}")

    # ---------- L1 词数（仅 WARN） ----------
    if main:
        w = _words(main)
        lo, hi = WORD_HINTS[mode]
        if not (lo <= w <= hi):
            rep.warn("L1", f"{main_name} has {w} words, outside the typical range of {lo}-{hi}"
                           f" (guideline only, see RULES-DERIVED §9)")

    # ---------- 素材标签编号 ----------
    def label_nums(kind):
        return sorted({int(x) for x in re.findall(rf"<{kind} (\d+)>", text)})

    pics, vids, auds = label_nums("Picture"), label_nums("Video"), label_nums("Audio")
    for kind, got, cap in (("Picture", pics, pictures), ("Video", vids, videos)):
        if got and got != list(range(1, len(got) + 1)):
            rep.err("R7", f"<{kind} N> labels must be numbered consecutively: {got}")
        if cap and got and max(got) > cap:
            rep.err("R7", f"<{kind} {max(got)}> exceeds the input count of {cap}")
    # R7/R8: 视频的同步音轨可以被提升为 <Audio N>，所以 audio 标签数可以超过输入音频数
    if auds:
        # R7/§2.5: Video 与 Audio 各自独立编号，序号不编码配对关系。官方 C4 只输出了
        # <Audio 2>（没有 <Audio 1>），所以音频标签不要求从 1 连续。
        cap = audios + videos
        if cap and max(auds) > cap:
            rep.err("R7", f"<Audio {max(auds)}> exceeds the maximum audio label number of {cap}"
                          f" ({audios} audio inputs and {videos} video soundtracks)")

    if not is_ref:
        _finish_base(rep, text)
        return rep

    _validate_ref(rep, secs, text)
    return rep


def _finish_base(rep: Report, text: str):
    for kind in ("Subject",):
        if re.search(rf"<{kind} \d+>", text):
            rep.err("M1", f"<{kind} N> labels are reserved for Ref2VA and cannot appear in the three-section template")


def _validate_ref(rep: Report, secs: dict, text: str):
    defs = secs.get("subject_definitions", "")
    summary = secs.get("summary", "")
    retention = secs.get("retention_analysis", "")

    # R10/R11 summary 任务类型前缀
    m = re.match(r"\[([^\]]+)\]", summary)
    if not m:
        rep.err("R10", "summary requires a bracketed task type prefix")
    else:
        parts = [p.strip() for p in m.group(1).split("+")]
        bad = [p for p in parts if p not in TASK_TYPES]
        if bad:
            rep.err("R10", f"Invalid task types {bad}. Allowed values: {sorted(TASK_TYPES)}")
        if len(parts) != len(set(parts)):
            rep.err("R11", f"Duplicate task types: {parts}")
        if " + " not in m.group(1) and len(parts) > 1:
            rep.err("R11", "Join multiple task types with ' + '")
        # R15 video editing 固定首句
        if "video editing" in parts:
            after = summary[m.end():].strip()
            if not after.startswith("The target video is an edited version of <Video"):
                rep.err("R15", "Follow the video editing summary prefix with "
                               "`The target video is an edited version of <Video 1>.`")

    # 两个不同的集合，别混：
    #   declared — 在 subject_definitions 里出现过的所有标签（含被内嵌引用的）
    #   tracked  — 自成一行的标签，即"需要后续单独追踪"的条目
    # R4/R5：只用来指明另一项出处的 <Picture N>/<Video N> 不单独立行，
    # 因此也不需要 retention 条目。官方 C3/C4 正是如此。
    declared = {f"<{k} {n}>" for k, n in
                re.findall(r"<(Subject|Picture|Video|Audio) (\d+)>", defs)}
    tracked = {m.group(1) for m in
               re.finditer(r"^(<(?:Subject|Picture|Video|Audio) \d+>)", defs, re.M)}
    if not tracked:
        rep.err("R3", "subject_definitions requires at least one reference label on its own line")

    # R14 summary 不得引入新标签
    in_summary = set(re.findall(r"<(?:Subject|Picture|Video|Audio) \d+>", summary))
    new_in_summary = in_summary - declared
    if new_in_summary:
        rep.err("R14", f"summary introduces undefined labels: {sorted(new_in_summary)}")

    # 使用前必须已定义（检查 detailed_description）
    used = set(re.findall(r"<(?:Subject|Picture|Video|Audio) \d+>",
                          secs.get("detailed_description", "")))
    undefined = used - declared
    if undefined:
        rep.err("R2", f"detailed_description uses undefined labels: {sorted(undefined)}")

    # R16-R18 retention
    ret_lines = [l.strip() for l in retention.splitlines() if l.strip()]
    covered = set()
    for line in ret_lines:
        lm = re.match(r"(<(Subject|Picture|Video|Audio) \d+>)\s*(\([^)]*\))?\s*:\s*"
                      r"([a-z_]+)\s*-\s*(.+)$", line)
        if not lm:
            rep.err("R19", f"Invalid retention entry: {line[:70]!r}")
            continue
        label, kind, _, marker, reason = lm.groups()
        covered.add(label)
        allowed = AUDIO_RETENTION if kind == "Audio" else VISUAL_RETENTION
        if marker not in allowed:
            rep.err("R17" if kind != "Audio" else "R18",
                    f"Invalid retention level {marker!r} for {label}. "
                    f"Allowed values: {sorted(allowed)}")
        if not reason.strip():
            rep.err("R19", f"Missing retention reason for {label}")

    uncovered = tracked - covered
    if uncovered:
        rep.err("R16", f"retention_analysis is missing tracked labels: {sorted(uncovered)}")
    extra = covered - declared
    if extra:
        rep.err("R16", f"retention_analysis contains undefined labels: {sorted(extra)}")

    # R22 (Sx) 禁入 retention
    if re.search(r"\(S\d", retention):
        rep.err("R22", "Remove (Sx) markers from retention_analysis")


# --------------------------------------------------------------------------- #

def _self_test() -> int:
    p = pathlib.Path(__file__).resolve().parent.parent / "references/official_ir.json"
    if not p.exists():
        print(f"Skipping self-test because reference data is missing at {p}")
        return 0
    pairs = json.loads(p.read_text())
    print(f"Self-test: all {len(pairs)} official IR outputs must pass\n" + "=" * 70)
    failed = 0
    for pair in pairs:
        content = pair["request"]["content"]
        counts = {"image_url": 0, "video_url": 0, "audio_url": 0}
        for c in content:
            if c["type"] in counts:
                counts[c["type"]] += 1
        rep = validate(pair["ir_output"], pair["mode"], pair["duration"],
                       pictures=counts["image_url"], videos=counts["video_url"],
                       audios=counts["audio_url"])
        status = "PASS" if rep.ok else "FAIL"
        if not rep.ok:
            failed += 1
        print(f"[{status}] {pair['id']:22s} mode={pair['mode']:7s} "
              f"errors={len(rep.errors)} warns={len(rep.warnings)}")
        for f in rep.findings:
            print(f"         {f.severity:5s} {f.rule:10s} {f.message}")
    print("=" * 70)
    if failed:
        print(f"{failed} of {len(pairs)} official outputs failed. "
              f"Check the validator against the Phase 2 acceptance criteria.")
        return 1
    print(f"All {len(pairs)} official outputs passed.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", nargs="?", help="Brief text file to validate")
    ap.add_argument("--mode", choices=sorted(ALL_MODES))
    ap.add_argument("--duration", type=float)
    ap.add_argument("--pictures", type=int, default=0)
    ap.add_argument("--videos", type=int, default=0)
    ap.add_argument("--audios", type=int, default=0)
    ap.add_argument("--allow-transitions", action="store_true")
    ap.add_argument("--json", action="store_true", help="Print results as JSON")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()

    if a.self_test:
        return _self_test()
    if not (a.file and a.mode and a.duration):
        ap.error("Supply a file, --mode and --duration, or use --self-test")

    rep = validate(pathlib.Path(a.file).read_text(), a.mode, a.duration,
                   pictures=a.pictures, videos=a.videos, audios=a.audios,
                   allow_transitions=a.allow_transitions)
    if a.json:
        print(json.dumps({"ok": rep.ok, "mode": rep.mode,
                          "findings": [f.__dict__ for f in rep.findings]},
                         ensure_ascii=False, indent=2))
    else:
        for f in rep.findings:
            print(f"{f.severity:5s} {f.rule:10s} {f.message}")
        print(f"\n{'PASS' if rep.ok else 'FAIL'} — "
              f"{len(rep.errors)} errors, {len(rep.warnings)} warnings")
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
