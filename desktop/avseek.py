"""音画拖动寻址（AV seek）预算与同步修复引擎。

纯标准库、确定性、无外部依赖。``desktop.pipeline`` 是对外的
``prepare/process/reset`` 入口，本模块承载全部业务机制。

工单六类现象与修复组一一对应
----------------------------
1. ``av_align``        拖动提交后，视频与音频在同一条主时间线上原子重锚；
                       旧代次的 ``timeupdate`` 一律拒绝，播放头不弹回、声音不滞后。
2. ``seek_generation`` 连续快进/快速三拖使用绝对目标位置 + 单调请求代次；
                       只有最新代次的寻址结果生效，旧结果丢弃，偏差不逐次累积。
3. ``subtitle_track`` 字幕轨道随每次提交寻址与每次时钟推进重新计算活动 cue；
                       拖到片尾再拖回，字幕一定落在新位置对应的 cue。
4. ``resume_frame``    暂停冻结主时钟与帧锚；恢复从暂停时的同一帧继续，
                       不多走一帧、画面不跳帧。
5. ``rate_seek``       倍速下主时钟按 ``rate`` 缩放，视频/音频/字幕共用同一速率；
                       寻址重锚不改变倍速，任意速率下音画偏差为 0。
6. ``end_frame``       接近结尾的寻址按“最近关键帧 + 前向解码”精确落帧；
                       尾段缺失时可恢复或保持最后一帧，结尾状态复位，绝不黑屏。

另有 :class:`SeekBudget`（代次/在途寻址预算）、若干 ``legacy_*`` 对照模型
（复现旧实现的每一类缺陷）以及 :func:`run_all_checks` 独立自检。
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from bisect import bisect_right
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "SCHEMA_VERSION",
    "DURATION",
    "FPS",
    "FRAME_DT",
    "TWO_THIRDS_RATIO",
    "CANONICAL_TARGET_2_3",
    "CANONICAL_START_POSITION",
    "SEGMENT_SECONDS",
    "DEFAULT_KEYFRAMES",
    "DEFAULT_CUES",
    "CATEGORY_NAMES",
    "INCIDENT_LABELS",
    "RATES",
    "EPS",
    "num",
    "clamp",
    "round6",
    "jsonable",
    "canonical_hash",
    "normalize_config",
    "Cue",
    "SubtitleTrack",
    "VideoTrack",
    "SingleAudioSource",
    "SeekBudget",
    "AVSeekPlayer",
    "run_event_script",
    "run_incident",
    "run_all_checks",
    "main",
    # 旧实现对照模型
    "legacy_half_beat_lag",
    "legacy_drag_audio_lag",
    "legacy_three_fast_forward",
    "legacy_triple_drag_results",
    "legacy_subtitle_stale_roundtrip",
    "legacy_pause_resume_frame_jump",
    "legacy_rate_seek_split",
    "legacy_end_black",
]

SCHEMA_VERSION = "pairwise-av-seek-budget/1"

#: 规范演示片：120 秒、30fps、每 10 秒一个关键帧（最后一个 GOP 为 [110,120)）。
DURATION = 120.0
FPS = 30.0
FRAME_DT = 1.0 / FPS
FRAME_COUNT = int(round(DURATION * FPS))  # 3600 个呈现帧，索引 0..3599

TWO_THIRDS_RATIO = 2.0 / 3.0
CANONICAL_TARGET_2_3 = round(DURATION * TWO_THIRDS_RATIO, 6)  # 80.0
CANONICAL_START_POSITION = 30.0
SEGMENT_SECONDS = 10.0

#: 关键帧时刻（秒）。片尾前最后一个关键帧在 110s。
DEFAULT_KEYFRAMES: List[float] = [float(s) for s in range(0, int(DURATION), int(SEGMENT_SECONDS))]

#: 规范字幕时间轴（c03 覆盖初始位置 30s；c08 覆盖 2/3 处 80s；120s 无字幕）。
DEFAULT_CUE_SPECS: List[Dict[str, Any]] = [
    {"id": "c01", "start": 0.0, "end": 8.0, "text": "开场字幕：序章"},
    {"id": "c02", "start": 12.0, "end": 18.0, "text": "第一场 · 城市街道"},
    {"id": "c03", "start": 26.0, "end": 34.0, "text": "第二场 · 咖啡馆（30 秒）"},
    {"id": "c04", "start": 40.0, "end": 46.0, "text": "第三场 · 十字路口"},
    {"id": "c05", "start": 52.0, "end": 58.0, "text": "第四场 · 站台"},
    {"id": "c06", "start": 60.0, "end": 66.0, "text": "第五场 · 对话"},
    {"id": "c07", "start": 70.0, "end": 76.0, "text": "第六场 · 雨夜"},
    {"id": "c08", "start": 78.0, "end": 84.0, "text": "第七场 · 重逢（80 秒处字幕）"},
    {"id": "c09", "start": 90.0, "end": 96.0, "text": "第八场 · 追逐"},
    {"id": "c10", "start": 100.0, "end": 106.0, "text": "第九场 · 真相"},
    {"id": "c11", "start": 108.0, "end": 114.0, "text": "片尾字幕 · 制作名单"},
    {"id": "c12", "start": 115.0, "end": 119.5, "text": "结束字幕 · 谢谢观看"},
]

#: 合法倍速集合（播放器常见档位；其余数值按 [0.05, 16] 收敛接受）。
RATES: Tuple[float, ...] = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0)

EPS = 1e-9
#: 一个 GOP 最多前向解码的帧数（10s * 30fps = 300），留 1 帧余量。
DECODE_FORWARD_BUDGET_FRAMES = int(SEGMENT_SECONDS * FPS) + 1
#: 唇音同步可接受误差（秒），约一帧多一点。
LIP_SYNC_TOLERANCE = 0.04

#: 八类业务判定标签（与任务族口径一致，0..7）。前六类依次对应题面六个现象。
CATEGORY_NAMES: Tuple[str, ...] = (
    "对齐重播",   # 0 现象1：寻址后音画重新对齐
    "微调补偿",   # 1 现象2：连续快进偏差收敛
    "拒绝定位",   # 2 代次守卫拒绝过期/越界定位
    "关键帧缺失",  # 3 现象6：近尾依赖关键帧+前向解码
    "缓冲不足",   # 4 尾段/网络缺口的可控缓冲
    "解码失败",   # 5 解码异常的结构化降级
    "越界",       # 6 目标超出 [0, duration] / 片尾边界
    "需复核",     # 7 无法识别的记录或不可恢复异常
)
INCIDENT_LABELS: Dict[int, int] = {1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 5}

_EVENT_TYPES = {
    "play", "resume", "pause", "toggle", "set_rate", "rate",
    "drag_begin", "begin_drag", "drag_update", "update_drag",
    "drag_commit", "commit_drag", "drag_end", "drag_cancel", "cancel_drag",
    "seek", "seek_to", "address", "seek_result", "deliver_result", "result",
    "timeupdate", "sync", "advance", "tick", "wait_network", "network_wait",
    "pump", "flush", "ended", "end", "finish", "drive_to_end",
    "fast_forward", "ff", "fastforward",
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def num(value: Any, default: float = 0.0) -> float:
    """宽容数值转换：bool 不算数；脏输入回退 default，绝不抛异常。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        if math.isnan(float(value)) or math.isinf(float(value)):
            return default
        return float(value)
    if isinstance(value, str):
        try:
            text = value.strip().replace(",", "")
            out = float(text)
            if math.isnan(out) or math.isinf(out):
                return default
            return out
        except (TypeError, ValueError):
            return default
    return default


def clamp(value: float, low: float, high: float) -> float:
    if high < low:
        low, high = high, low
    return max(low, min(high, value))


def round6(value: float) -> float:
    return round(float(value) + 0.0, 6)


def jsonable(value: Any) -> Any:
    """把内部对象转成 JSON 友好的普通结构。"""
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return jsonable(value.to_dict())
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return value
    return str(value)


def canonical_hash(payload: Any) -> str:
    text = json.dumps(jsonable(payload), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ratio_to_time(ratio: Any, duration: float) -> float:
    return round6(clamp(num(ratio, 0.0), 0.0, 1.0) * duration)


def _default_cues() -> List["Cue"]:
    """从规范规格构造默认 cue（Cue 类在本函数之后定义，调用时已就绪）。"""
    return [Cue(str(spec["id"]), float(spec["start"]), float(spec["end"]), str(spec["text"]))
            for spec in DEFAULT_CUE_SPECS]


def normalize_cues(raw: Any, duration: float) -> List["Cue"]:
    """把任意 cue 描述归一化为有序、区间合法的 :class:`Cue` 列表。"""
    if raw is None:
        return _default_cues()
    if isinstance(raw, Cue):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return _default_cues()
    cues: List[Cue] = []
    for idx, item in enumerate(raw):
        try:
            if isinstance(item, Cue):
                cue = item
            elif isinstance(item, dict):
                start = num(item.get("start", item.get("begin", 0.0)))
                end = num(item.get("end", item.get("stop", start + 4.0)))
                text = str(item.get("text", item.get("content", item.get("label", ""))))
                cid = str(item.get("id", item.get("cue_id", f"cue-{idx + 1:02d}")))
                cue = Cue(cid, start, end, text)
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                start, end = num(item[0]), num(item[1])
                text = str(item[2]) if len(item) > 2 else ""
                cid = str(item[3]) if len(item) > 3 else f"cue-{idx + 1:02d}"
                cue = Cue(cid, start, end, text)
            else:
                continue
            start = clamp(cue.start, 0.0, duration)
            end = clamp(cue.end, 0.0, duration)
            if end < start:
                start, end = end, start
            if end <= start:
                end = min(duration, start + FRAME_DT)
            cues.append(Cue(cue.cid, round6(start), round6(end), cue.text))
        except Exception:  # noqa: BLE001 - 单条脏 cue 不应拖垮整轨
            continue
    cues.sort(key=lambda c: (c.start, c.end, c.cid))
    return cues or _default_cues()


def normalize_config(config: Optional[Dict[str, Any]] = None, **overrides: Any) -> Dict[str, Any]:
    """归一化播放器配置；脏值回退默认并记录 warnings。"""
    raw: Dict[str, Any] = {}
    if isinstance(config, dict):
        raw.update(config)
    raw.update({k: v for k, v in overrides.items() if v is not None})

    warnings: List[str] = []
    duration = num(raw.get("duration"), DURATION)
    if not (1.0 <= duration <= 24 * 3600.0):
        warnings.append(f"duration={raw.get('duration')!r} 越界，回退 {DURATION}")
        duration = DURATION
    duration = round6(duration)

    fps = num(raw.get("fps"), FPS)
    if not (1.0 <= fps <= 240.0):
        warnings.append(f"fps={raw.get('fps')!r} 非法，回退 {FPS}")
        fps = FPS
    fps = float(int(round(fps)))

    rate = num(raw.get("rate", raw.get("playback_rate")), 1.0)
    if not (0.05 <= rate <= 16.0):
        warnings.append(f"rate={raw.get('rate')!r} 非法，回退 1.0")
        rate = 1.0
    rate = round(rate, 3)

    initial = clamp(num(raw.get("initial_position", raw.get("position")), CANONICAL_START_POSITION),
                    0.0, duration)
    initial = round6(initial)

    keyframes_raw = raw.get("keyframes")
    if keyframes_raw is None:
        keyframes = [k for k in DEFAULT_KEYFRAMES if k < duration - EPS]
        if duration not in keyframes:
            keyframes.append(duration)  # 片尾 EOS 关键帧
    else:
        try:
            keyframes = sorted({round6(clamp(num(k), 0.0, duration)) for k in keyframes_raw})
            if not keyframes or keyframes[0] > EPS:
                keyframes.insert(0, 0.0)
            if keyframes[-1] < duration - EPS:
                keyframes.append(duration)
        except Exception:  # noqa: BLE001
            keyframes = [0.0, duration]

    segment_seconds = num(raw.get("segment_seconds"), SEGMENT_SECONDS)
    if not (0.1 <= segment_seconds <= duration):
        segment_seconds = SEGMENT_SECONDS

    missing = raw.get("missing_segments", raw.get("unbuffered_segments", []))
    try:
        missing_segments = sorted({int(num(s)) for s in missing}) if isinstance(missing, (list, tuple, set)) else []
    except Exception:  # noqa: BLE001
        missing_segments = []

    network = str(raw.get("network", "up")).lower()
    if network not in ("up", "down", "ok", "offline"):
        network = "up"
    if network == "ok":
        network = "up"
    if network == "offline":
        network = "down"

    sink_latency = clamp(num(raw.get("audio_sink_latency"), 0.0), 0.0, 2.0)

    return {
        "duration": duration,
        "fps": fps,
        "rate": rate,
        "initial_position": initial,
        "keyframes": keyframes,
        "segment_seconds": round6(segment_seconds),
        "cues": normalize_cues(raw.get("cues"), duration),
        "missing_segments": missing_segments,
        "network": network,
        "audio_sink_latency": round6(sink_latency),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 字幕轨道：随寻址/时钟重算活动 cue（修复现象 3）
# ---------------------------------------------------------------------------

class Cue:
    __slots__ = ("cid", "start", "end", "text")

    def __init__(self, cid: str, start: float, end: float, text: str) -> None:
        self.cid = str(cid)
        self.start = round6(start)
        self.end = round6(end)
        self.text = str(text)

    def active_at(self, t: float) -> bool:
        return self.start - EPS <= t < self.end - EPS or (
            abs(t - self.end) <= EPS and t <= self.end + EPS and self.end >= 0
            and t >= self.start - EPS
        )

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.cid, "start": self.start, "end": self.end, "text": self.text}

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"Cue({self.cid}, {self.start}->{self.end}, {self.text!r})"


#: 模块级规范 cue 实例（Cue 定义之后构造）。
DEFAULT_CUES: List[Cue] = _default_cues()


class SubtitleTrack:
    """确定性字幕轨。

    旧实现的字幕渲染只挂在 ``timeupdate`` 上且寻址路径不通知字幕轨，
    所以拖到片尾再拖回时画面位置变了、字幕仍是旧 cue。这里任何位置变化
    都必须显式调用 :meth:`sync`。
    """

    def __init__(self, cues: Optional[Sequence[Cue]] = None) -> None:
        self.cues: List[Cue] = sorted(list(cues or DEFAULT_CUES), key=lambda c: (c.start, c.end))
        self._starts = [c.start for c in self.cues]
        self.rendered: Optional[Cue] = None
        self.render_history: List[Dict[str, Any]] = []

    def active_at(self, t: float) -> List[Cue]:
        t = float(t)
        idx = bisect_right(self._starts, t + EPS) - 1
        active: List[Cue] = []
        # 区间数量很少；从候选位置向前检查重叠/边界。
        for cue in self.cues[max(0, idx - 1): idx + 2]:
            if cue.start - EPS <= t < cue.end - EPS:
                active.append(cue)
            elif abs(t - cue.end) <= EPS and cue.start - EPS <= t <= cue.end + EPS:
                active.append(cue)
        return active

    def sync(self, t: float) -> Dict[str, Any]:
        """把字幕渲染同步到媒体时间 ``t``，返回当前字幕快照。"""
        active = self.active_at(t)
        current = active[0] if active else None
        if current is not self.rendered:
            self.rendered = current
            self.render_history.append({
                "at": round6(t),
                "cue_id": current.cid if current else None,
                "text": current.text if current else "",
            })
        return self.snapshot(t)

    def seek(self, t: float) -> Dict[str, Any]:
        return self.sync(t)

    def snapshot(self, t: Optional[float] = None) -> Dict[str, Any]:
        cue = self.rendered
        return {
            "cue_id": cue.cid if cue else None,
            "text": cue.text if cue else "",
            "start": cue.start if cue else None,
            "end": cue.end if cue else None,
            "active_ids": [c.cid for c in self.active_at(t if t is not None else (cue.start if cue else 0.0))],
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cues": [c.to_dict() for c in self.cues],
            "rendered": self.rendered.to_dict() if self.rendered else None,
            "render_history": self.render_history[-12:],
        }


# ---------------------------------------------------------------------------
# 视频轨道：关键帧 + 前向解码的确定性落帧（修复现象 6）
# ---------------------------------------------------------------------------

class VideoTrack:
    """按 fps 把媒体时间映射到呈现帧，并模拟关键帧寻址与前向解码预算。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        cfg = config if isinstance(config, dict) else normalize_config()
        self.duration = float(cfg["duration"])
        self.fps = float(cfg["fps"])
        self.frame_dt = 1.0 / self.fps
        self.frame_count = int(round(self.duration * self.fps))
        self.keyframes: List[float] = [float(k) for k in cfg["keyframes"]]
        self.keyframe_indexes: Dict[float, int] = {
            round6(k): int(round(k * self.fps)) for k in self.keyframes
        }
        self.segment_seconds = float(cfg["segment_seconds"])
        self.segment_count = max(1, int(math.ceil(self.duration / self.segment_seconds)))
        missing = set(int(s) for s in cfg.get("missing_segments", []))
        self.available_segments: set[int] = {i for i in range(self.segment_count) if i not in missing}

    def segment_index_at(self, t: float) -> int:
        return min(int(math.floor(clamp(t, 0.0, self.duration) / self.segment_seconds)),
                   self.segment_count - 1)

    def frame_index_at(self, t: float) -> int:
        """媒体时间对应的呈现帧序号；片尾时刻收敛到最后一帧。"""
        t = clamp(float(t), 0.0, self.duration)
        idx = int(math.floor(t * self.fps + 1e-9))
        return max(0, min(idx, self.frame_count - 1))

    def keyframe_before(self, t: float) -> Tuple[float, int]:
        t = clamp(float(t), 0.0, self.duration)
        chosen = self.keyframes[0]
        for k in self.keyframes:
            if k <= t + EPS:
                chosen = k
            else:
                break
        return round6(chosen), self.keyframe_indexes.get(round6(chosen),
                                                          int(round(chosen * self.fps)))

    def add_segment(self, index: int) -> None:
        self.available_segments.add(int(index))

    def resolve(self, t: float) -> Dict[str, Any]:
        """解析 ``t`` 处实际可呈现的帧。

        修复后的寻址策略：落在最近的前向关键帧，再按帧前向解码到目标帧；
        只要分段已就绪且前向解码帧数在预算内，就一定返回非黑帧。
        """
        target = round6(clamp(num(t, 0.0), 0.0, self.duration))
        frame_index = self.frame_index_at(target)
        kf_time, kf_index = self.keyframe_before(target)
        forward_frames = max(0, frame_index - kf_index)
        seg = self.segment_index_at(target)
        segment_ready = seg in self.available_segments
        decode_within_budget = forward_frames <= DECODE_FORWARD_BUDGET_FRAMES
        decodable = segment_ready and decode_within_budget
        frame = {
            "present": decodable,
            "black": not decodable,
            "time": target,
            "frame_index": frame_index,
            "frame_time": round6(frame_index / self.fps),
            "keyframe_at": kf_time,
            "keyframe_index": kf_index,
            "decode_forward_frames": forward_frames,
            "decode_budget_frames": DECODE_FORWARD_BUDGET_FRAMES,
            "segment": seg,
            "segment_ready": segment_ready,
            "decode_within_budget": decode_within_budget,
            "frame_id": f"frame-{frame_index:05d}@t{target:.3f}",
            "reason": "ok" if decodable else (
                "segment_not_buffered" if not segment_ready else "decode_forward_budget_exceeded"
            ),
        }
        return frame

    def best_available_frame(self, t: float) -> Optional[Dict[str, Any]]:
        """从 ``t`` 向前找第一个分段已就绪、可解码的关键帧落帧（安全保持）。"""
        target = clamp(float(t), 0.0, self.duration)
        candidates = [k for k in self.keyframes if k <= target + EPS]
        for kf_time in reversed(candidates):
            frame = self.resolve(kf_time)
            if frame.get("present"):
                return frame
        return self.resolve(0.0) if self.resolve(0.0).get("present") else None

    def last_frame(self) -> Dict[str, Any]:
        return self.resolve(self.duration)


# ---------------------------------------------------------------------------
# 单一音源（修复现象 2 的叠音问题，也是代次机制的发声侧）
# ---------------------------------------------------------------------------

class SingleAudioSource:
    """一个播放器会话内唯一的音源实例；新代次发声先取消旧代次 cue。"""

    def __init__(self, source_id: str = "single-av-audio-source://player") -> None:
        self.source_id = source_id
        self.kind = "single_media_audio_element"
        self.active_cues: Dict[int, Dict[str, Any]] = {}
        self.cue_log: List[Dict[str, Any]] = []
        self.play_count = 0
        self.pause_count = 0
        self.flush_count = 0

    def play(self, position: float, seq: int) -> None:
        self.play_count += 1
        self.cue_log.append({"type": "source_play", "position": round6(position), "seq": seq})

    def pause(self, seq: int) -> None:
        self.pause_count += 1
        self.cue_log.append({"type": "source_pause", "seq": seq})

    def flush(self, gen: Optional[int] = None, reason: str = "seek_flush") -> int:
        """寻址时清空音频输出队列里的旧采样（修复“声音慢半拍”的关键动作）。"""
        self.flush_count += 1
        stopped = self.stop_all(reason=reason)
        self.cue_log.append({"type": "audio_sink_flush", "gen": gen,
                            "stopped_cues": stopped, "seq": self.flush_count})
        return len(stopped)

    def start_cue(self, generation: int, position: float, seq: int) -> Dict[str, Any]:
        for old_gen in list(self.active_cues):
            self.stop_cue(old_gen, reason="superseded_by_generation")
        cue = {"gen": int(generation), "position": round6(position), "seq": seq}
        self.active_cues[int(generation)] = cue
        self.cue_log.append({"type": "cue_start", **cue, "source_id": self.source_id})
        return dict(cue)

    def stop_cue(self, generation: int, reason: str = "stopped") -> bool:
        cue = self.active_cues.pop(int(generation), None)
        if cue is not None:
            self.cue_log.append({"type": "cue_stop", "gen": generation, "reason": reason})
        return cue is not None

    def stop_all(self, reason: str = "stop_all") -> List[int]:
        generations = list(self.active_cues.keys())
        self.active_cues.clear()
        for gen in generations:
            self.cue_log.append({"type": "cue_stop", "gen": gen, "reason": reason})
        return generations

    def active_count(self) -> int:
        return len(self.active_cues)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_id": self.source_id,
            "kind": self.kind,
            "source_instances": 1,
            "active_cue_count": self.active_count(),
            "play_count": self.play_count,
            "pause_count": self.pause_count,
            "flush_count": self.flush_count,
            "cue_log_tail": self.cue_log[-10:],
        }


# ---------------------------------------------------------------------------
# 寻址预算 / 请求代次
# ---------------------------------------------------------------------------

class SeekBudget:
    """寻址预算 / 单调请求代次注册表。

    “seek budget” 的含义：一次拖动风暴里只有最新一个寻址有权生效，
    其余在途请求在预算登记时立即被标记为 ``superseded``，其异步结果
    到达时由代次守卫丢弃。

    * 每次 :meth:`open` 使 ``generation`` 单调 +1（代次是唯一裁决依据）；
    * 打开新请求时，仍处于 pending 的旧请求全部标记 ``superseded``；
    * :meth:`mark_applied` 只把当前代次置为 applied；
    * 历史请求全部保留在 ``requests`` 中供审计与乱序结果核对。
    """

    def __init__(self) -> None:
        self.generation = 0
        self.requests: List[Dict[str, Any]] = []
        self.superseded_count = 0

    def open(self, target: float, reason: str = "seek") -> Dict[str, Any]:
        self.generation += 1
        gen = self.generation
        request = {
            "gen": gen,
            "target": round6(target),
            "reason": reason,
            "status": "pending",  # pending -> superseded / applied
            "superseded_by": None,
        }
        self.requests.append(request)
        for old in self.requests[:-1]:
            if old["status"] == "pending":
                old["status"] = "superseded"
                old["superseded_by"] = gen
                self.superseded_count += 1
        return dict(request)

    def mark_applied(self, gen: int) -> None:
        for req in self.requests:
            if req["gen"] == gen:
                req["status"] = "applied"

    def get(self, gen: int) -> Optional[Dict[str, Any]]:
        for req in self.requests:
            if req["gen"] == gen:
                return req
        return None


# ---------------------------------------------------------------------------
# 修复后的播放器：单一主时钟 + 原子 A/V/字幕重锚 + 代次守卫 + 结尾状态机
# ---------------------------------------------------------------------------

class AVSeekPlayer:
    """确定性的音视频拖动寻址播放器模型。

    状态机：``idle -> playing <-> paused``；
    ``playing -> buffering -> playing``；
    ``playing/paused -> ended``；
    ``ended --seek--> paused``；``ended --play--> 从 0 重播 -> playing``。
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = normalize_config(config)
        self.duration = self.config["duration"]
        self.fps = self.config["fps"]
        self.rate = self.config["rate"]
        self.audio_sink_latency = self.config["audio_sink_latency"]

        self.subtitles = SubtitleTrack(self.config["cues"])
        self.video = VideoTrack(self.config)
        self.audio = SingleAudioSource()
        self.source_instances = 1  # 全生命周期只构造一个音源

        self.budget = SeekBudget()
        self.seek_requests: List[Dict[str, Any]] = self.budget.requests

        self.step = 0
        self.position = self.config["initial_position"]
        self.latest_position = self.position
        # 两条呈现时钟在修复后始终跟随同一主位置；保留独立字段以计量偏差。
        self.video_pos = self.position
        self.audio_pos = self.position
        self.max_av_drift = 0.0
        self.sync_samples: List[Dict[str, Any]] = []

        self.state = "idle"
        self.playing = False
        self.ended = False
        self.icon = "play"  # playing/buffering 显示暂停图标，其余显示播放图标

        self.drag: Optional[Dict[str, Any]] = None
        self.preview_position: Optional[float] = None

        self.applied_targets: List[float] = []
        self.stale_results: List[Dict[str, Any]] = []
        self.sound_events: List[Dict[str, Any]] = []
        self.av_rebase_events: List[Dict[str, Any]] = []
        self.ui_sync_rejections = 0

        self.pending_downloads: List[Dict[str, Any]] = []
        self.network_errors: List[Dict[str, Any]] = []
        self.stall_events: List[Dict[str, Any]] = []
        self._buffering_segment: Optional[int] = None

        self.events: List[Dict[str, Any]] = []
        self.last_play_start: Optional[float] = None
        self.last_good_frame = self.video.resolve(self.position)
        if self.last_good_frame["black"]:
            # 初始位置所在分段未就绪：回退到最近可呈现关键帧，保证开局无黑帧。
            hold = self.video.best_available_frame(self.position)
            if hold is not None:
                self.last_good_frame = hold

        missing_now = [i for i in range(self.video.segment_count)
                       if i not in self.video.available_segments]
        self._log("player_created", schema=SCHEMA_VERSION, duration=self.duration,
                  fps=self.fps, rate=self.rate, initial_position=self.position,
                  cue_count=len(self.subtitles.cues),
                  keyframes=list(self.video.keyframes),
                  missing_segments=missing_now)
        self.subtitles.sync(self.position)

    # -- 审计与状态 -------------------------------------------------------
    def _log(self, event_type: str, **data: Any) -> Dict[str, Any]:
        self.step += 1
        event: Dict[str, Any] = {"seq": self.step, "type": event_type}
        for key, value in data.items():
            event[key] = jsonable(value)
        self.events.append(event)
        return event

    def _set_state(self, state: str) -> None:
        self.state = state
        self.playing = state == "playing"
        self.icon = "pause" if state in ("playing", "buffering") else "play"

    def _record_drift(self) -> float:
        drift = round6(abs(self.video_pos - self.audio_pos))
        self.max_av_drift = max(self.max_av_drift, drift)
        return drift

    # -- UI 快照 ----------------------------------------------------------
    def render_view(self) -> Dict[str, Any]:
        if self.drag and self.drag.get("active"):
            thumb = float(self.drag["preview_position"])
            mode = "drag_preview"
        else:
            thumb = self.position
            mode = "committed"
        frame = self.video.resolve(self.position)
        if frame.get("black") and self.last_good_frame and self.last_good_frame.get("present"):
            frame = self.last_good_frame  # 缺口/解码失败时保持最后可呈现帧，绝不黑屏
        drift = self._record_drift()
        return {
            "state": self.state,
            "playing": self.playing,
            "icon": self.icon,
            "show_pause_icon": self.icon == "pause",
            "ended": self.ended,
            "rate": self.rate,
            "thumb_position": round6(thumb),
            "thumb_ratio": round6(thumb / self.duration) if self.duration else 0.0,
            "mode": mode,
            "drag_active": bool(self.drag and self.drag.get("active")),
            "preview_position": self.preview_position,
            "position": round6(self.position),
            "engine_position": round6(self.position),
            "latest_position": round6(self.latest_position),
            "video_position": round6(self.video_pos),
            "audio_position": round6(self.audio_pos),
            "av_drift": drift,
            "max_av_drift": round6(self.max_av_drift),
            "lip_sync_tolerance": LIP_SYNC_TOLERANCE,
            "subtitle": self.subtitles.snapshot(self.position),
            "frame": jsonable(frame),
            "frame_present": bool(frame and frame.get("present")),
            "frame_black": bool(frame and frame.get("black")),
            "frame_index": frame.get("frame_index") if frame else None,
            "seek_generation": self.budget.generation,
            "pending_seek_count": sum(1 for r in self.seek_requests if r["status"] == "pending"),
            "applied_targets": list(self.applied_targets),
            "button": {"icon": self.icon,
                       "would_do": "pause" if self.state in ("playing", "buffering") else "play"},
            "source": self.audio.to_dict(),
        }

    # -- 拖动：预览与提交分离（现象 1 的交互层） ---------------------------
    def begin_drag(self) -> Dict[str, Any]:
        start = round6(self.position)
        self.drag = {
            "active": True,
            "start_position": start,
            "start_ratio": round6(start / self.duration) if self.duration else 0.0,
            "preview_position": start,
            "preview_ratio": round6(start / self.duration) if self.duration else 0.0,
            "frames": [],
        }
        self.preview_position = start
        self._log("drag_begin", start_position=start)
        return self.render_view()

    def update_drag(self, ratio: Any = None, position: Any = None) -> Dict[str, Any]:
        if not self.drag or not self.drag.get("active"):
            self.begin_drag()
        assert self.drag is not None
        if position is not None:
            target = clamp(num(position, self.position), 0.0, self.duration)
            ratio_value = target / self.duration if self.duration else 0.0
        else:
            ratio_value = clamp(num(ratio, self.drag["preview_ratio"]), 0.0, 1.0)
        target = _ratio_to_time(ratio_value, self.duration)
        self.drag["preview_position"] = target
        self.drag["preview_ratio"] = round6(ratio_value)
        self.preview_position = target
        gesture_frame = {"index": len(self.drag["frames"]), "ratio": round6(ratio_value),
                         "position": target,
                         "media_frame": self.video.frame_index_at(target)}
        self.drag["frames"].append(gesture_frame)
        return dict(gesture_frame)

    def commit_drag(self) -> Dict[str, Any]:
        if not self.drag:
            return self.seek_to(self.position, reason="drag_commit_without_gesture")
        target = float(self.drag["preview_position"])
        frame_count = len(self.drag.get("frames", []))
        start = self.drag.get("start_position")
        self.drag["active"] = False
        self._log("drag_commit", target=target, gesture_frame_count=frame_count, drag_start=start)
        return self.seek_to(target, reason="drag_release")

    def cancel_drag(self) -> Dict[str, Any]:
        if self.drag:
            restored = self.drag.get("start_position", self.position)
            self.drag = None
            self.preview_position = None
            self._log("drag_cancel", restored_position=restored)
        return {"cancelled": True, "position": round6(self.position)}

    def drag_to_commit(self, ratio: Any = None, position: Any = None) -> Dict[str, Any]:
        """测试/脚本便利方法：完整手势 begin -> update -> commit。"""
        self.begin_drag()
        if position is not None:
            self.update_drag(position=position)
        else:
            self.update_drag(ratio)
        return self.commit_drag()

    # -- 寻址：代次 + 原子重锚（现象 1/2/5/6 的核心） ---------------------
    def _rebase_av_subtitles(self, t: float, gen: int, reason: str) -> Dict[str, Any]:
        """把主位置、视频时钟、音频时钟、字幕轨在同一步内重锚到 ``t``。"""
        self.position = t
        self.latest_position = t
        self.video_pos = t
        self.audio_pos = t
        self.max_av_drift = max(self.max_av_drift, 0.0)
        # 清空音频输出队列中的旧采样并复用唯一音源（修复“慢半拍/叠音”）。
        flushed = self.audio.flush(gen=gen, reason=f"seek_rebase:{reason}")
        subtitle_snap = self.subtitles.sync(t)
        frame = self.video.resolve(t)
        if frame.get("present"):
            self.last_good_frame = frame
        else:
            # 目标分段未就绪/超出解码预算：回退到最近可呈现关键帧并发起分段请求。
            hold = self.video.best_available_frame(t)
            if hold is not None and hold.get("present"):
                self.last_good_frame = hold
            if frame.get("reason") == "segment_not_buffered":
                self._request_segment(frame["segment"], gen)
        event = {
            "gen": gen, "target": t, "reason": reason,
            "video_position": self.video_pos, "audio_position": self.audio_pos,
            "subtitle_cue_id": subtitle_snap["cue_id"],
            "frame_index": frame.get("frame_index"),
            "frame_present": bool(frame.get("present")),
            "audio_sink_cues_flushed": flushed,
            "audio_sink_latency_compensated": self.audio_sink_latency,
        }
        self.av_rebase_events.append(event)
        self._log("av_rebase", **event)
        return event

    def seek_to(self, target: Any, reason: str = "seek") -> Dict[str, Any]:
        raw = num(target, self.position)
        t = round6(clamp(raw, 0.0, self.duration))
        clamped = abs(raw - t) > EPS or raw < -EPS or raw > self.duration + EPS
        request = self.budget.open(t, reason=reason)
        gen = request["gen"]

        # 无论播放/暂停/结尾，提交即原子重锚（恢复锚点同步更新，修复现象 4 的根）。
        self._rebase_av_subtitles(t, gen, reason)

        if self.state == "ended" or self.ended:
            # 片尾后寻址：状态复位到 paused、按钮回 play（现象 3/6 的状态机部分）。
            self.ended = False
            self._set_state("paused")
        elif self.state == "idle":
            self._set_state("paused")
        # playing / paused / buffering 保持用户意图状态。

        frame = self.video.resolve(t)
        if not frame.get("present") and frame.get("reason") == "segment_not_buffered":
            self._enter_buffering(frame["segment"], gen)

        request["clamped"] = bool(clamped)
        request["requested"] = round6(raw)
        self._log("seek_committed", gen=gen, target=t, requested=round6(raw),
                  clamped=clamped, reason=reason, state=self.state, icon=self.icon,
                  frame_index=frame.get("frame_index"), segment=frame.get("segment"))
        return request

    def deliver_seek_result(self, generation: int, position: Any = None) -> Dict[str, Any]:
        """异步寻址结果到达：只有当前代次生效，旧代次丢弃（现象 2）。"""
        gen = int(num(generation, self.budget.generation))
        if gen != self.budget.generation:
            record = {
                "gen": gen, "current_gen": self.budget.generation,
                "position": None if position is None else round6(num(position, 0.0)),
            }
            self.stale_results.append(record)
            self.ui_sync_rejections += 1
            self._log("seek_result_stale", **record, reason="stale_generation")
            return {"applied": False, "reason": "stale_generation",
                    "gen": gen, "current_gen": self.budget.generation}

        t = self.position if position is None else round6(
            clamp(num(position, self.position), 0.0, self.duration))
        # 当前代次结果确认：再次对齐三条时间线，防止异步回调携带旧坐标。
        self.position = t
        self.latest_position = t
        self.video_pos = t
        self.audio_pos = t
        self.budget.mark_applied(gen)
        self.applied_targets.append(t)
        cue = self.audio.start_cue(gen, t, self.step + 1)
        self.sound_events.append({"gen": gen, "position": t, "seq": self.step + 1,
                                  "source_id": self.audio.source_id})
        self.max_av_drift = max(self.max_av_drift, self._record_drift())
        frame = self.video.resolve(t)
        if frame.get("present"):
            self.last_good_frame = frame
        self._log("seek_result_applied", gen=gen, target=t, source_id=self.audio.source_id,
                  frame_index=frame.get("frame_index"))
        return {"applied": True, "reason": "current_generation", "gen": gen,
                "position": t, "source_id": self.audio.source_id, "cue": cue,
                "frame": jsonable(frame)}

    def on_timeupdate(self, reported_position: Any, generation: Optional[int] = None,
                      track: str = "video") -> Dict[str, Any]:
        """播放器周期同步；拖动中或旧代次快照不得回写滑块/时钟（现象 1）。"""
        reported = round6(clamp(num(reported_position, self.position), 0.0, self.duration))
        if self.drag and self.drag.get("active"):
            self.ui_sync_rejections += 1
            self._log("timeupdate_ignored_drag", reported=reported, reason="preview_owns_thumb")
            return {"accepted": False, "reason": "drag_preview_active",
                    "thumb": self.render_view()["thumb_position"]}
        if generation is not None and int(generation) < self.budget.generation:
            self.ui_sync_rejections += 1
            self.stale_results.append({"gen": int(generation),
                                       "current_gen": self.budget.generation,
                                       "position": reported, "via": "timeupdate"})
            self._log("timeupdate_stale_generation", reported=reported,
                      gen=int(generation), current=self.budget.generation)
            return {"accepted": False, "reason": "stale_generation",
                    "gen": int(generation), "current_gen": self.budget.generation,
                    "thumb": self.render_view()["thumb_position"]}
        # 被接受的同步样本视为协调器校正：两条时钟一起对齐到上报位置。
        self.position = reported
        self.latest_position = max(self.latest_position, reported) if self.state != "paused" \
            else self.latest_position
        if track == "audio":
            self.audio_pos = reported
            self.video_pos = reported
        else:
            self.video_pos = reported
            self.audio_pos = reported
        self.subtitles.sync(reported)
        self._record_drift()
        return {"accepted": True, "reason": "synced", "position": reported, "thumb": reported}

    # -- 倍速（现象 5） ----------------------------------------------------
    def set_rate(self, rate: Any) -> Dict[str, Any]:
        r = num(rate, self.rate)
        if not (0.05 <= r <= 16.0):
            self._log("rate_rejected", requested=rate, current=self.rate, reason="out_of_range")
            return {"ok": False, "accepted": False, "rate": self.rate,
                    "reason": "rate_out_of_range", "requested": rate}
        r = round(r, 3)
        old = self.rate
        self.rate = r
        # 不改位置：倍速切换只改变后续时钟的缩放系数，锚点保持。
        self._log("rate_changed", old_rate=old, new_rate=r, position=self.position)
        return {"ok": True, "accepted": True, "old_rate": old, "rate": r,
                "position": round6(self.position)}

    # -- 播放控制与结尾复位（现象 4/6） -----------------------------------
    def play(self, reason: str = "user_play") -> Dict[str, Any]:
        if self.state in ("playing", "buffering"):
            return {"action": "already_playing", "state": self.state, "icon": self.icon,
                    "position": round6(self.position), "rate": self.rate}
        if self.state == "ended" or self.ended:
            # 结尾处未拖动直接点播放：标准行为是从头重播。
            self.seek_to(0.0, reason="restart_from_end")
        frame = self.video.resolve(self.position)
        if not frame.get("present"):
            self._enter_buffering(frame["segment"])
            return {"action": "buffering", "state": self.state, "icon": self.icon,
                    "position": round6(self.position), "rate": self.rate}
        self._set_state("playing")
        self.ended = False
        self.last_play_start = round6(self.position)
        resume_frame_index = self.video.frame_index_at(self.position)
        self.audio.play(self.position, self.step)
        self._log("play", position=round6(self.position), rate=self.rate, reason=reason,
                  resume_from_latest=round6(self.position) == round6(self.latest_position),
                  resume_frame_index=resume_frame_index)
        return {"action": "play", "state": self.state, "icon": self.icon,
                "position": round6(self.position), "resume_start": round6(self.position),
                "rate": self.rate, "first_frame_index": resume_frame_index,
                "resume_frame_index": resume_frame_index}

    def pause(self, reason: str = "user_pause") -> Dict[str, Any]:
        paused_frame = self.video.frame_index_at(self.position)
        self._set_state("paused")
        self.audio.pause(self.step)
        self.audio.stop_all(reason="pause")
        self._log("pause", position=round6(self.position), reason=reason,
                  paused_frame_index=paused_frame)
        return {"action": "pause", "state": self.state, "icon": self.icon,
                "position": round6(self.position), "paused_frame_index": paused_frame}

    def toggle(self) -> Dict[str, Any]:
        view = self.render_view()
        if self.state in ("playing", "buffering"):
            result = self.pause(reason="toggle_pause")
        else:
            result = self.play(reason="toggle_play")
        result["button_before"] = view["icon"]
        return result

    def on_ended(self) -> Dict[str, Any]:
        """自然播放到结尾：复位状态/图标，保留最后一帧（现象 6 不黑屏）。"""
        self.position = self.duration
        self.latest_position = self.duration
        self.video_pos = self.duration
        self.audio_pos = self.duration
        self.ended = True
        self.drag = None
        self.preview_position = None
        self._buffering_segment = None
        self._set_state("ended")
        self.audio.stop_all(reason="ended")
        self.audio.pause(self.step)
        last = self.video.last_frame()
        self.last_good_frame = last  # 片尾保留最后一帧，而不是黑帧
        self.subtitles.sync(self.duration)
        self._record_drift()
        self._log("ended", position=self.duration, icon=self.icon, playing=False,
                  button_label="play", state_reset=True, last_frame_index=last["frame_index"],
                  last_frame_black=last["black"])
        return {"state": "ended", "icon": "play", "playing": False,
                "position": self.duration, "reset": True,
                "last_frame": jsonable(last)}

    # -- 时钟推进（按倍速缩放的单一主时钟；现象 4/5） ----------------------
    def advance(self, wall_seconds: Any, slice_media: float = 0.5) -> Dict[str, Any]:
        """推进 ``wall_seconds`` 秒墙钟时间；媒体位移 = 墙钟 * rate。"""
        dt = num(wall_seconds, 0.0)
        if dt <= EPS:
            return {"moved_media": 0.0, "moved_wall": 0.0, "state": self.state,
                    "stalled": False, "ended": False, "position": round6(self.position)}
        if self.state != "playing":
            return {"moved_media": 0.0, "moved_wall": dt, "state": self.state,
                    "stalled": self.state == "buffering", "ended": self.state == "ended",
                    "at": round6(self.position), "position": round6(self.position)}

        start_position = self.position
        media_total = dt * self.rate
        remaining = media_total
        while remaining > EPS and self.state == "playing":
            frame = self.video.resolve(self.position)
            if not frame.get("present"):
                self._enter_buffering(frame["segment"])
                return {"moved_media": round6(self.position - start_position),
                        "moved_wall": dt, "stalled": True, "ended": False,
                        "at": round6(self.position), "segment": self._buffering_segment,
                        "state": self.state, "rate": self.rate}
            step = min(slice_media, remaining)
            nxt = self.position + step
            if nxt >= self.duration - EPS:
                self.position = self.duration
                self.video_pos = self.duration
                self.audio_pos = self.duration
                self.on_ended()
                return {"moved_media": round6(self.duration - start_position),
                        "moved_wall": dt, "stalled": False, "ended": True,
                        "position": self.duration, "rate": self.rate}
            self.position = nxt  # 内部保持全精度时钟；输出统一 round6
            self.video_pos = self.position
            self.audio_pos = self.position
            self.subtitles.sync(self.position)
            cur_frame = self.video.resolve(self.position)
            if cur_frame.get("present"):
                self.last_good_frame = cur_frame
            remaining -= step

        drift = self._record_drift()
        sample = {"seq": self.step + 1, "wall_dt": round6(dt), "rate": self.rate,
                  "position": round6(self.position), "video": round6(self.video_pos),
                  "audio": round6(self.audio_pos), "drift": drift}
        self.sync_samples.append(sample)
        self._log("advance", **{k: v for k, v in sample.items() if k != "seq"})
        # 时间预算恰好耗尽在缺口起点时补检边界。
        frame = self.video.resolve(self.position)
        if self.state == "playing" and not frame.get("present"):
            self._enter_buffering(frame["segment"])
            return {"moved_media": round6(self.position - start_position),
                    "moved_wall": dt, "stalled": True, "ended": False,
                    "at": round6(self.position), "segment": self._buffering_segment,
                    "state": self.state, "rate": self.rate}
        return {"moved_media": round6(self.position - start_position),
                "moved_wall": dt, "stalled": False, "ended": False,
                "position": round6(self.position), "rate": self.rate,
                "video_position": round6(self.video_pos),
                "audio_position": round6(self.audio_pos), "drift": drift,
                "frame_index": self.video.frame_index_at(self.position)}

    def fast_forward(self, seconds: Any = 10.0) -> Dict[str, Any]:
        """快进 N 秒：从权威主位置算绝对目标再寻址（不做增量累加）。"""
        step = clamp(num(seconds, 10.0), 0.0, self.duration)
        target = clamp(self.position + step, 0.0, self.duration)
        return self.seek_to(target, reason=f"fast_forward_{round6(step)}s")

    # -- 分段缓冲 / 网络恢复（现象 6 的容错支撑） --------------------------
    def _enter_buffering(self, segment: int, generation: Optional[int] = None) -> None:
        self._buffering_segment = int(segment)
        self._set_state("buffering")
        event = {"at": round6(self.position), "segment": int(segment),
                 "interval": [round6(segment * self.video.segment_seconds),
                              round6(min(self.duration, (segment + 1) * self.video.segment_seconds))]}
        self.stall_events.append(event)
        self._log("stall_waiting_segment", **event)
        self._request_segment(segment, generation)

    def _request_segment(self, index: int, generation: Optional[int] = None) -> None:
        index = int(index)
        if index in self.video.available_segments:
            return
        if any(p["index"] == index for p in self.pending_downloads):
            return
        if self.config["network"] == "down":
            if any(e.get("segment") == index and e.get("code") == "SEGMENT_UNREACHABLE"
                   for e in self.network_errors):
                return
            error = {
                "code": "SEGMENT_UNREACHABLE",
                "segment": index,
                "interval": [round6(index * self.video.segment_seconds),
                             round6(min(self.duration, (index + 1) * self.video.segment_seconds))],
                "message": f"分段 {index} 不可达：网络不可用，保持最后可呈现帧",
                "recoverable": True,
            }
            self.network_errors.append(error)
            self._log("segment_request_failed", segment=index, code=error["code"])
            return
        due = self.step + 1
        self.pending_downloads.append({"index": index, "due": due, "generation": generation})
        self._log("segment_requested", segment=index, due_seq=due)

    def pump_network(self) -> List[int]:
        self.step += 1
        done: List[int] = []
        kept: List[Dict[str, Any]] = []
        for pending in self.pending_downloads:
            if pending["due"] <= self.step:
                self.video.add_segment(pending["index"])
                done.append(pending["index"])
                self._log("segment_buffered", segment=pending["index"],
                          available=sorted(self.video.available_segments))
                frame = self.video.resolve(self.position)
                if frame.get("present"):
                    self.last_good_frame = frame
                if self.state == "buffering" and self.video.resolve(self.position).get("present"):
                    self._set_state("playing")
                    self.audio.play(self.position, self.step)
                    self._log("playback_resumed_after_buffer", at=round6(self.position))
            else:
                kept.append(pending)
        self.pending_downloads = kept
        return done

    def wait_network(self, max_pumps: int = 64) -> List[int]:
        done: List[int] = []
        for _ in range(max_pumps):
            if not self.pending_downloads:
                break
            done.extend(self.pump_network())
        return done

    # -- 事件脚本回放 -----------------------------------------------------
    def replay(self, events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        trace: List[Dict[str, Any]] = []
        for raw_event in events:
            event = raw_event if isinstance(raw_event, dict) else {"type": "noop", "raw": str(raw_event)}
            kind = str(event.get("type", event.get("event", "noop"))).lower()
            record: Dict[str, Any] = {"type": kind}
            if kind in ("play", "resume"):
                record["result"] = self.play()
            elif kind == "pause":
                record["result"] = self.pause()
            elif kind == "toggle":
                record["result"] = self.toggle()
            elif kind in ("set_rate", "rate"):
                record["result"] = self.set_rate(event.get("rate", event.get("value", 1.0)))
            elif kind in ("drag_begin", "begin_drag"):
                record["result"] = self.begin_drag()
            elif kind in ("drag_update", "update_drag"):
                record["frame"] = self.update_drag(event.get("ratio"), event.get("position"))
            elif kind in ("drag_commit", "commit_drag", "drag_end"):
                if event.get("ratio") is not None and not (self.drag and self.drag.get("active")):
                    self.begin_drag()
                    self.update_drag(event.get("ratio"))
                record["request"] = self.commit_drag()
            elif kind in ("drag_cancel", "cancel_drag"):
                record["result"] = self.cancel_drag()
            elif kind in ("seek", "seek_to", "address"):
                target = event.get("position", event.get("target", event.get("time")))
                if target is None:
                    target = _ratio_to_time(event.get("ratio", TWO_THIRDS_RATIO), self.duration)
                record["request"] = self.seek_to(target, reason="script_seek")
            elif kind in ("fast_forward", "ff", "fastforward"):
                record["request"] = self.fast_forward(event.get("seconds", 10.0))
            elif kind in ("seek_result", "deliver_result", "result"):
                record["delivery"] = self.deliver_seek_result(
                    event.get("gen", self.budget.generation), event.get("position"))
            elif kind in ("timeupdate", "sync"):
                record["sync"] = self.on_timeupdate(
                    event.get("position", self.position), event.get("generation"),
                    track=str(event.get("track", "video")))
            elif kind in ("advance", "tick"):
                record["advance"] = self.advance(event.get("seconds", event.get("dt", 1.0)))
            elif kind in ("wait_network", "network_wait", "pump", "flush"):
                record["downloaded"] = self.wait_network() if kind != "pump" else self.pump_network()
            elif kind in ("ended", "end", "finish"):
                record["end"] = self.on_ended()
            elif kind == "drive_to_end":
                record["drive"] = drive_player_to_end(self)
            else:
                record["note"] = "unrecognized event"
            record["state_after"] = self.state
            record["position_after"] = round6(self.position)
            record["icon_after"] = self.icon
            trace.append(jsonable(record))

        invariants = {
            "single_source": self.source_instances == 1 and bool(self.audio.source_id),
            "max_concurrent_voices_at_most_one": self.audio.active_count() <= 1,
            "generation_guard_intact": all(
                int(item["gen"]) <= self.budget.generation for item in self.stale_results),
            "zero_av_drift": self.max_av_drift <= LIP_SYNC_TOLERANCE,
            "no_black_frame_at_final": not self.render_view()["frame_black"],
        }
        return {
            "ok": True,
            "schema": SCHEMA_VERSION,
            "event_count": len(trace),
            "events": trace,
            "final": self.render_view(),
            "invariants": invariants,
            "applied_targets": list(self.applied_targets),
            "stale_results": list(self.stale_results),
            "sound_events": list(self.sound_events),
            "max_av_drift": round6(self.max_av_drift),
            "player_summary": self.to_dict(),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "state": self.state,
            "icon": self.icon,
            "rate": self.rate,
            "position": round6(self.position),
            "latest_position": round6(self.latest_position),
            "video_position": round6(self.video_pos),
            "audio_position": round6(self.audio_pos),
            "max_av_drift": round6(self.max_av_drift),
            "seek_generation": self.budget.generation,
            "seek_requests": list(self.seek_requests),
            "applied_targets": list(self.applied_targets),
            "stale_results": list(self.stale_results),
            "sound_events": list(self.sound_events),
            "av_rebase_events": list(self.av_rebase_events),
            "stall_events": list(self.stall_events),
            "network_errors": list(self.network_errors),
            "subtitle": self.subtitles.to_dict(),
            "video": {"duration": self.duration, "fps": self.fps, "keyframes": self.video.keyframes,
                      "available_segments": sorted(self.video.available_segments)},
            "source": self.audio.to_dict(),
            "event_count": len(self.events),
        }


def drive_player_to_end(player: AVSeekPlayer, max_calls: int = 600) -> Dict[str, Any]:
    """用确定性时钟把播放器推进到结尾，缺口处自动等分段下载。"""
    player.play()
    downloaded: List[int] = []
    calls = 0
    while player.state != "ended" and calls < max_calls:
        calls += 1
        adv = player.advance(1.0)
        if adv.get("stalled"):
            downloaded.extend(player.wait_network())
            if player.state == "buffering":
                player.play()
        if adv.get("ended"):
            break
    return {
        "reached_end": player.state == "ended" and abs(player.position - player.duration) < EPS,
        "calls": calls,
        "downloaded_segments": sorted(set(downloaded)),
        "final_ranges": sorted(player.video.available_segments),
        "position": round6(player.position),
        "state": player.state,
    }


def run_event_script(events: Sequence[Dict[str, Any]],
                     config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """在一个新播放器上回放通用事件脚本（批量入口的事件轨）。"""
    player = AVSeekPlayer(config)
    return player.replay(events)


# ---------------------------------------------------------------------------
# 旧实现对照模型：复现题面六类缺陷，用于自检对照（不是交付主路径）
# ---------------------------------------------------------------------------

def legacy_half_beat_lag(target: float = CANONICAL_TARGET_2_3,
                          sink_latency: float = 0.25) -> Dict[str, Any]:
    """旧实现：寻址只重锚视频，音频输出队列残留旧采样，慢约半拍（0.25s）。"""
    video_position = target
    audio_position = round6(target - sink_latency)
    return {
        "model": "legacy_independent_audio_sink",
        "target": target,
        "video_position": video_position,
        "audio_position": audio_position,
        "audio_lag_seconds": round6(video_position - audio_position),
        "bug_reproduced": (video_position - audio_position) > 0.01,
        "root_cause": "seek 未 flush 音频队列、未原子重锚音频时钟",
    }


def legacy_drag_audio_lag(start: float = CANONICAL_START_POSITION,
                          target: float = CANONICAL_TARGET_2_3,
                          wall_seconds: float = 1.0, rate: float = 1.0) -> Dict[str, Any]:
    """旧实现：拖动提交后视频跳到 80，音频时钟仍从旧锚点 30 继续走。"""
    video_position = round6(target + wall_seconds * rate)
    audio_position = round6(start + wall_seconds * rate)
    lag = round6(video_position - audio_position)
    return {
        "model": "legacy_split_clocks_no_generation",
        "start": start, "target": target,
        "video_position": video_position,
        "audio_position": audio_position,
        "audio_lag_seconds": lag,
        "snapped_back": False,
        "bug_reproduced": lag >= (target - start) - 1e-9,
        "root_cause": "音视频时钟分离且旧代次 timeupdate 可回写播放头",
    }


def legacy_three_fast_forward(start: float = CANONICAL_START_POSITION,
                              step: float = 10.0, count: int = 3,
                              extra_frame_per_ff: float = FRAME_DT) -> Dict[str, Any]:
    """旧实现：连续快进用增量累加，每次还多计一个帧节拍，误差逐次增大。"""
    position = start
    errors: List[float] = []
    positions: List[float] = []
    for i in range(count):
        position = position + step + extra_frame_per_ff  # 增量 + 陈旧 rAF 帧
        expected = start + (i + 1) * step
        errors.append(round6(abs(position - expected)))
        positions.append(round6(position))
    growing = all(errors[i] < errors[i + 1] for i in range(len(errors) - 1))
    return {
        "model": "legacy_incremental_ff_accumulation",
        "positions": positions,
        "expected_positions": [round6(start + (i + 1) * step) for i in range(count)],
        "drift_errors": errors,
        "drift_grows_each_time": growing,
        "bug_reproduced": growing and errors[-1] > 0,
        "root_cause": "增量寻址累加舍入/多余帧节拍；应从权威位置算绝对目标",
    }


def legacy_triple_drag_results(targets: Sequence[float] = (40.0, 60.0, 80.0)) -> Dict[str, Any]:
    """旧实现：三次拖动各建独立异步寻址且无代次守卫，乱序结果互相覆盖。"""
    # 三个在途结果按 gen1/gen2/gen3 依次到达并各自“生效”，最后一个到达的
    # 是 gen1（网络乱序），播放头被写回 40，而用户最后拖到 80。
    applied_order = [targets[0], targets[1], targets[2], targets[0]]
    final_position = applied_order[-1]
    return {
        "model": "legacy_unguarded_seek_results",
        "targets": list(targets),
        "applied_order": applied_order,
        "final_position": final_position,
        "user_last_target": targets[-1],
        "final_error_seconds": round6(abs(final_position - targets[-1])),
        "source_instances": len(targets),
        "max_concurrent_voices": len(targets),
        "overlap": True,
        "bug_reproduced": final_position != targets[-1],
        "root_cause": "缺少单调代次，旧结果可以覆盖新目标，且每次寻址新建音源",
    }


def legacy_subtitle_stale_roundtrip(original_cue_id: str = "c03",
                                    return_cue_id: str = "c08") -> Dict[str, Any]:
    """旧实现：字幕轨不订阅寻址事件，片尾往返后仍渲染旧 cue。"""
    return {
        "model": "legacy_subtitle_not_seek_aware",
        "cue_before_trip": original_cue_id,
        "cue_after_end_and_back": original_cue_id,
        "expected_cue_after_return": return_cue_id,
        "stale": True,
        "bug_reproduced": original_cue_id != return_cue_id,
        "root_cause": "seek 路径只更新视频/音频，没有调用字幕轨重算活动 cue",
    }


def legacy_pause_resume_frame_jump(paused_at: float = CANONICAL_START_POSITION + 2.0,
                                   jump_frames: int = 1) -> Dict[str, Any]:
    """旧实现：恢复时陈旧 rAF/解码回调先呈现下一帧，时钟多走一帧。"""
    paused_frame_index = int(math.floor(paused_at * FPS + 1e-9))
    resume_frame_index = paused_frame_index + jump_frames
    # 先按帧序号定位再换算时间，避免 round6 量化把 961/30 舍回第 960 帧。
    resume_position = round6(resume_frame_index / FPS)
    return {
        "model": "legacy_resume_stale_frame_tick",
        "paused_position": round6(paused_at),
        "paused_frame_index": paused_frame_index,
        "resume_position": resume_position,
        "resume_frame_index": resume_frame_index,
        "jump_frames": jump_frames,
        "bug_reproduced": jump_frames == 1 and resume_frame_index == paused_frame_index + 1,
        "root_cause": "暂停未冻结帧锚，恢复时残留帧回调凭空推进一帧",
    }


def legacy_rate_seek_split(rate: float = 2.0, target: float = 60.0,
                           wall_seconds: float = 10.0) -> Dict[str, Any]:
    """旧实现：倍速下寻址只重锚视频，音频仍按 1x 时钟推进，彻底分家。"""
    video_position = round6(target + wall_seconds * rate)
    audio_position = round6(target + wall_seconds * 1.0)  # 音频倍速未生效/未重锚缩放
    split = round6(video_position - audio_position)
    return {
        "model": "legacy_rate_clocks_diverge",
        "rate": rate, "target": target, "wall_seconds": wall_seconds,
        "video_position": video_position,
        "audio_position": audio_position,
        "av_split_seconds": split,
        "bug_reproduced": split > 1.0,
        "root_cause": "主时钟 rate 没有同时缩放视频与音频，寻址重锚也未统一速率",
    }


def legacy_end_black(target: float = 118.8) -> Dict[str, Any]:
    """旧实现：近尾寻址落到未加载尾段/越界帧索引，解码器返回黑屏。"""
    return {
        "model": "legacy_end_seek_black",
        "target": target,
        "video_frame": None,
        "shown": "black",
        "black": True,
        "bug_reproduced": True,
        "root_cause": "没有最近关键帧+前向解码策略，尾段缺失时无最后帧保持/降级",
    }


# ---------------------------------------------------------------------------
# 六个修复组的确定性场景（自检与 process 的业务记录共用）
# ---------------------------------------------------------------------------

class _Checks:
    def __init__(self, key: str, title: str, symptom: str, principle: str,
                 label: Optional[int] = None) -> None:
        self.key = key
        self.title = title
        self.symptom = symptom
        self.principle = principle
        self.label = label
        self.checks: List[Dict[str, Any]] = []
        self.evidence: Dict[str, Any] = {}
        self.legacy: Dict[str, Any] = {}

    def check(self, name: str, ok: bool, detail: Any = None) -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": jsonable(detail)})
        return bool(ok)

    def set_evidence(self, **kwargs: Any) -> None:
        self.evidence.update(jsonable(kwargs))

    def set_legacy(self, legacy: Dict[str, Any]) -> None:
        self.legacy = jsonable(legacy)

    def report(self) -> Dict[str, Any]:
        passed = sum(1 for c in self.checks if c["ok"])
        return {
            "key": self.key,
            "title": self.title,
            "symptom": self.symptom,
            "principle": self.principle,
            "label": self.label,
            "check_count": len(self.checks),
            "passed_count": passed,
            "failed_count": len(self.checks) - passed,
            "status": "pass" if passed == len(self.checks) else "fail",
            "checks": self.checks,
            "evidence": self.evidence,
            "legacy": self.legacy,
        }


def _group_incident_1() -> Dict[str, Any]:
    g = _Checks("i1_av_align", "现象1 拖动后音画对齐",
                "拖动进度条之后，声音比画面慢半拍", "拖动预览分离 + 提交即原子重锚 + 旧代次拒绝",
                label=0)
    p = AVSeekPlayer({"initial_position": CANONICAL_START_POSITION})
    g.check("初始播放头在 30s", p.position == 30.0, p.position)

    p.begin_drag()
    frame = p.update_drag(TWO_THIRDS_RATIO)
    view = p.render_view()
    g.check("拖动预览帧落在 80s", abs(frame["position"] - 80.0) < EPS, frame)
    g.check("拖动中滑块显示预览 80 且模式为 drag_preview",
            view["thumb_position"] == 80.0 and view["mode"] == "drag_preview",
            {"thumb": view["thumb_position"], "mode": view["mode"]})
    g.check("拖动中引擎位置仍为 30（预览不提交）", p.position == 30.0 and p.video_pos == 30.0,
            {"position": p.position})

    commit = p.commit_drag()
    g.check("松手只提交一次寻址 gen1@80",
            commit["gen"] == 1 and commit["target"] == 80.0 and len(p.seek_requests) == 1,
            commit)
    view = p.render_view()
    g.check("提交后滑块/主位置/视频/音频时钟全部在 80",
            view["thumb_position"] == 80.0 and p.position == 80.0
            and p.video_pos == 80.0 and p.audio_pos == 80.0,
            {"position": p.position, "video": p.video_pos, "audio": p.audio_pos})
    g.check("提交时音频输出队列被 flush（消除慢半拍残留）",
            p.audio.flush_count >= 1 and len(p.av_rebase_events) == 1
            and p.av_rebase_events[0]["audio_sink_cues_flushed"] >= 0,
            p.av_rebase_events[-1])

    stale = p.on_timeupdate(30.0, generation=0, track="audio")
    g.check("旧代次(gen0)的 30s timeupdate 被拒绝",
            stale["accepted"] is False and stale["reason"] == "stale_generation", stale)
    g.check("拒绝旧 tick 后播放头不弹回 30", p.position == 80.0 and p.audio_pos == 80.0,
            {"position": p.position, "audio": p.audio_pos})

    applied = p.deliver_seek_result(1, 80.0)
    g.check("当前 gen1 结果在 80 生效", applied["applied"] is True and p.applied_targets == [80.0],
            applied)
    adv = p.advance(0.5) if p.state == "playing" else None
    # 提交后状态保持 paused（初始 idle->paused）；手动播放后再推进验证对齐。
    p.play()
    adv = p.advance(0.5)
    g.check("寻址后播放 0.5s，音视频位置同为 80.5、偏差 0",
            adv["position"] == 80.5 and adv["video_position"] == 80.5
            and adv["audio_position"] == 80.5 and adv["drift"] == 0.0, adv)
    g.check("全流程最大音画偏差为 0（在容差内）", p.max_av_drift <= LIP_SYNC_TOLERANCE,
            {"max_av_drift": p.max_av_drift})

    half = legacy_half_beat_lag()
    g.set_legacy(half)
    g.check("对照：旧实现确实慢半拍 0.25s", half["bug_reproduced"] and half["audio_lag_seconds"] == 0.25,
            half)
    lag = legacy_drag_audio_lag()
    g.check("对照：无代次/分时钟旧模型出现 50s 级滞后", lag["bug_reproduced"], lag)
    g.set_evidence(final=p.render_view(), drift=p.max_av_drift,
                  rebase=p.av_rebase_events[-1])
    return g.report()


def _group_incident_2() -> Dict[str, Any]:
    g = _Checks("i2_seek_generation", "现象2 连续快进偏差累积",
                "连着快进三次，偏差一次比一次大", "绝对目标 + 单调代次；旧结果一律丢弃；单一音源",
                label=1)
    p = AVSeekPlayer({"initial_position": CANONICAL_START_POSITION})
    gens: List[int] = []
    for target in (40.0, 60.0, 80.0):
        gens.append(p.drag_to_commit(position=target)["gen"])
    g.check("三次快速拖动得到代次 1,2,3", gens == [1, 2, 3], gens)
    g.check("前两个请求被标记 superseded",
            p.seek_requests[0]["status"] == "superseded"
            and p.seek_requests[1]["status"] == "superseded"
            and p.seek_requests[2]["status"] == "pending",
            [{"gen": r["gen"], "status": r["status"]} for r in p.seek_requests])

    r1 = p.deliver_seek_result(1, 40.0)
    r2 = p.deliver_seek_result(2, 60.0)
    g.check("乱序到达的 gen1/gen2 结果均被拒绝",
            r1["applied"] is False and r1["reason"] == "stale_generation"
            and r2["applied"] is False and r2["reason"] == "stale_generation",
            [r1, r2])
    ok3 = p.deliver_seek_result(3, 80.0)
    g.check("当前 gen3 结果在 80 生效",
            ok3["applied"] is True and p.applied_targets == [80.0] and p.position == 80.0, ok3)
    late2 = p.deliver_seek_result(2, 60.0)
    g.check("当前代次已生效后迟到的 gen2 仍被拒绝",
            late2["applied"] is False
            and [s["gen"] for s in p.stale_results] == [1, 2, 2],
            {"late": late2, "stale_gens": [s["gen"] for s in p.stale_results]})
    g.check("只在最新位置 80 发出一个声音，且至多一个活动音源",
            [e["position"] for e in p.sound_events] == [80.0]
            and p.audio.active_count() <= 1 and p.source_instances == 1,
            {"sound_events": p.sound_events, "active": p.audio.active_count()})

    # 连续三次 +10s 快进：固定引擎用绝对目标，误差恒为 0。
    p2 = AVSeekPlayer({"initial_position": 30.0})
    ff_positions = [p2.fast_forward(10.0)["target"] for _ in range(3)]
    g.check("三次快进的绝对目标为 40/50/60（无增量累积）", ff_positions == [40.0, 50.0, 60.0],
            ff_positions)
    p2.deliver_seek_result(p2.budget.generation, 60.0)
    g.check("三次快进后权威位置精确为 60，零累积误差", p2.position == 60.0, p2.position)

    legacy_ff = legacy_three_fast_forward()
    g.set_legacy({"fast_forward": legacy_ff,
                  "triple_results": legacy_triple_drag_results()})
    g.check("对照：旧增量快进误差逐次增大（0.033/0.067/0.1）",
            legacy_ff["drift_grows_each_time"] and legacy_ff["drift_errors"] == [
                round6(FRAME_DT), round6(2 * FRAME_DT), round6(3 * FRAME_DT)],
            legacy_ff["drift_errors"])
    legacy_triple = legacy_triple_drag_results()
    g.check("对照：旧无代次三拖最终被乱序结果写回 40，误差 40",
            legacy_triple["bug_reproduced"] and legacy_triple["final_error_seconds"] == 40.0,
            legacy_triple)
    g.set_evidence(gens=gens, applied_targets=p.applied_targets,
                   stale_gens=[s["gen"] for s in p.stale_results],
                   sound_positions=[e["position"] for e in p.sound_events])
    return g.report()


def _group_incident_3() -> Dict[str, Any]:
    g = _Checks("i3_subtitle_track", "现象3 片尾往返字幕滞留",
                "拖到片尾再拖回来，字幕还停在原来的位置", "字幕轨是寻址的一等公民，每次 seek 重算 cue",
                label=2)
    cues = DEFAULT_CUES
    c03 = next(c for c in cues if c.cid == "c03")
    c08 = next(c for c in cues if c.cid == "c08")
    p = AVSeekPlayer({"initial_position": CANONICAL_START_POSITION, "cues": [c.to_dict() for c in cues]})
    snap0 = p.subtitles.snapshot(30.0)
    g.check("30s 处字幕为 c03（原位置字幕）", snap0["cue_id"] == "c03" and "咖啡馆" in snap0["text"],
            snap0)

    end = drive_player_to_end(p)
    g.check("一路播放真正到达 120s ended",
            end["reached_end"] and p.state == "ended" and p.position == 120.0, end)
    snap_end = p.subtitles.snapshot(p.position)
    g.check("片尾 120s 无活动字幕（字幕已清空）", snap_end["cue_id"] is None and snap_end["text"] == "",
            snap_end)
    g.check("片尾状态按钮复位为 play", p.icon == "play" and p.playing is False, p.render_view()["icon"])

    back = p.drag_to_commit(TWO_THIRDS_RATIO)  # 80s
    g.check("片尾后拖回 80 被接受：状态 paused、ended 清除、图标 play",
            back["target"] == 80.0 and p.position == 80.0 and p.state == "paused"
            and p.ended is False and p.icon == "play",
            {"request": back, "state": p.state, "icon": p.icon})
    snap80 = p.subtitles.snapshot(80.0)
    g.check("拖回 80s 后字幕切换为 c08（重逢 cue）",
            snap80["cue_id"] == "c08" and snap80["text"] == c08.text and "80" in c08.text,
            snap80)
    view = p.render_view()
    g.check("渲染视图中的字幕就是 c08，不再显示 c03",
            view["subtitle"]["cue_id"] == "c08" and view["subtitle"]["text"] == c08.text,
            view["subtitle"])
    history_ids = [h["cue_id"] for h in p.subtitles.render_history]
    g.check("字幕渲染历史记录了 c03 -> (None) -> c08 的迁移",
            "c03" in history_ids and "c08" in history_ids and history_ids[-1] == "c08",
            history_ids)

    click = p.toggle()
    g.check("拖回后点击播放从 80 起播且字幕仍为 c08",
            click["action"] == "play" and click["position"] == 80.0 and p.state == "playing"
            and p.subtitles.rendered is not None and p.subtitles.rendered.cid == "c08", click)
    adv = p.advance(2.0)
    g.check("播放 2s 到 82s，字幕仍落在 c08 区间 [78,84)",
            adv["position"] == 82.0 and p.subtitles.rendered.cid == "c08", adv)

    legacy = legacy_subtitle_stale_roundtrip()
    g.set_legacy(legacy)
    g.check("对照：旧字幕轨片尾往返后仍停在 c03",
            legacy["stale"] and legacy["cue_after_end_and_back"] == "c03", legacy)
    g.set_evidence(cue_at_30=snap0["cue_id"], cue_at_end=snap_end["cue_id"],
                   cue_at_80=snap80["cue_id"], history=history_ids)
    return g.report()


def _group_incident_4() -> Dict[str, Any]:
    g = _Checks("i4_resume_frame", "现象4 暂停继续凭空跳帧",
                "按暂停再继续，画面凭空跳了一帧", "暂停冻结主时钟与帧锚，恢复从同一帧继续",
                label=3)
    p = AVSeekPlayer({"initial_position": CANONICAL_START_POSITION})
    p.play()
    adv = p.advance(2.0)  # 30 -> 32
    g.check("播放 2s 后位于 32s", adv["position"] == 32.0, adv)
    paused = p.pause()
    paused_index = paused["paused_frame_index"]
    g.check("暂停记录帧索引为 floor(32*30)=960", paused_index == 960, paused)

    # 暂停期间流逝任意墙钟时间，位置/帧都不动。
    frozen = p.advance(120.0)
    g.check("暂停期间推进 120s 墙钟不产生位移", frozen["moved_media"] == 0.0 and p.position == 32.0,
            frozen)

    resume = p.toggle()  # paused -> play
    resume_index = resume["resume_frame_index"]
    g.check("恢复动作从 32s 起播，且首帧就是暂停时的第 960 帧（跳 0 帧）",
            resume["action"] == "play" and resume["position"] == 32.0
            and resume["resume_start"] == 32.0 and resume_index == paused_index == 960,
            {"resume": resume, "paused_index": paused_index})
    g.check("恢复后当前呈现帧索引仍为 960", p.video.frame_index_at(p.position) == 960,
            p.video.frame_index_at(p.position))

    one_frame = p.advance(FRAME_DT)
    g.check("精确推进一帧时长后才来到第 961 帧（帧由媒体时间驱动）",
            abs(one_frame["position"] - (32.0 + FRAME_DT)) < 1e-6
            and one_frame["frame_index"] == 961, one_frame)

    legacy = legacy_pause_resume_frame_jump(32.0)
    g.set_legacy(legacy)
    g.check("对照：旧实现恢复时多跳恰好 1 帧（960 -> 961 且位置 +1/30）",
            legacy["bug_reproduced"] and legacy["jump_frames"] == 1
            and legacy["paused_frame_index"] == 960 and legacy["resume_frame_index"] == 961,
            legacy)
    g.set_evidence(paused_frame=960, resume_frame=resume_index,
                   after_one_frame=one_frame["frame_index"])
    return g.report()


def _group_incident_5() -> Dict[str, Any]:
    g = _Checks("i5_rate_seek", "现象5 倍速拖动音画分家",
                "倍速状态下拖动，音画彻底分家", "单一主时钟按 rate 缩放；寻址原子重锚且保持倍速",
                label=4)
    p = AVSeekPlayer({"initial_position": 30.0, "rate": 2.0})
    g.check("初始倍速为 2.0", p.rate == 2.0, p.rate)
    p.play()
    warm = p.advance(5.0)  # 墙钟 5s * 2 = 媒体 +10 -> 40
    g.check("2x 播放墙钟 5s 后到 40s", warm["position"] == 40.0 and warm["drift"] == 0.0, warm)

    seek = p.drag_to_commit(position=60.0)  # 倍速中拖动
    g.check("倍速中拖动提交到 60，代次 1", seek["target"] == 60.0 and seek["gen"] == 1, seek)
    g.check("寻址后倍速保持 2.0（不被重置为 1x）", p.rate == 2.0, p.rate)
    g.check("寻址瞬间视频/音频/主位置同为 60",
            p.position == 60.0 and p.video_pos == 60.0 and p.audio_pos == 60.0,
            {"p": p.position, "v": p.video_pos, "a": p.audio_pos})
    p.deliver_seek_result(1, 60.0)
    adv = p.advance(10.0)  # 墙钟 10s * 2 = +20 -> 80
    g.check("2x 下寻址后推进墙钟 10s：位置 80 且音画偏差 0",
            adv["position"] == 80.0 and adv["video_position"] == 80.0
            and adv["audio_position"] == 80.0 and adv["drift"] == 0.0, adv)
    g.check("倍速拖动全流程最大偏差为 0", p.max_av_drift <= LIP_SYNC_TOLERANCE,
            p.max_av_drift)
    snap = p.subtitles.snapshot(p.position)
    g.check("倍速推进到 80 字幕仍正确（c08）", snap["cue_id"] == "c08", snap)

    # 全档位矩阵：任意 rate 下寻址后推进，两条时钟都按同一 rate 走。
    matrix: List[Dict[str, Any]] = []
    matrix_ok = True
    for rate in RATES:
        q = AVSeekPlayer({"initial_position": 10.0, "rate": rate})
        q.play()
        q.drag_to_commit(position=50.0)
        q.deliver_seek_result(q.budget.generation, 50.0)
        out = q.advance(2.0)  # 墙钟 2s
        expected = round6(min(50.0 + 2.0 * rate, q.duration))
        row = {"rate": rate, "position": out["position"], "expected": expected,
               "drift": out["drift"], "rate_kept": q.rate == rate}
        matrix.append(row)
        if abs(out["position"] - expected) > 1e-6 or out["drift"] > LIP_SYNC_TOLERANCE \
                or not row["rate_kept"]:
            matrix_ok = False
    g.check("0.5x~4x 全档位：寻址后位移=目标+墙钟*rate 且偏差为 0、倍速保持", matrix_ok, matrix)

    # 播放中切换倍速不跳位置。
    r = p.set_rate(0.5)
    before = p.position
    out = p.advance(2.0)  # 80 + 1 = 81
    g.check("播放中切到 0.5x 不跳位，随后 2s 墙钟前进 1s 到 81",
            r["accepted"] is True and before == 80.0 and out["position"] == 81.0,
            {"rate": r, "before": before, "advance": out["position"]})

    legacy = legacy_rate_seek_split(rate=2.0, target=60.0, wall_seconds=10.0)
    g.set_legacy(legacy)
    g.check("对照：旧倍速拖动后音画分裂 10s",
            legacy["bug_reproduced"] and legacy["av_split_seconds"] == 10.0, legacy)
    g.set_evidence(rate_matrix=matrix, max_drift=p.max_av_drift)
    return g.report()


def _group_incident_6() -> Dict[str, Any]:
    g = _Checks("i6_end_frame", "现象6 近结尾拖动黑屏",
                "拖到接近结尾时播放器直接黑屏", "关键帧+前向解码落帧；尾段可恢复；结尾保留最后帧",
                label=5)
    p = AVSeekPlayer({"initial_position": 0.0})
    near_targets = [110.0, 115.0, 118.8, 119.5, 119.99]
    rows: List[Dict[str, Any]] = []
    all_rendered = True
    for t in near_targets:
        frame = p.video.resolve(t)
        rows.append({"target": t, "frame_index": frame["frame_index"],
                      "keyframe_at": frame["keyframe_at"],
                      "forward": frame["decode_forward_frames"],
                      "present": frame["present"], "black": frame["black"]})
        if frame["black"] or not frame["present"]:
            all_rendered = False
    f118 = p.video.resolve(118.8)
    g.check("近尾 118.8s（ratio 0.99）解析到第 3564 帧、最近关键帧 110s、前向 264 帧",
            f118["frame_index"] == 3564 and f118["keyframe_at"] == 110.0
            and f118["decode_forward_frames"] == 264 and f118["present"] is True
            and f118["black"] is False and f118["decode_within_budget"] is True, f118)
    g.check("110~119.99s 全部目标都能落非黑帧", all_rendered, rows)

    # 走完整寻址流程到 118.8：视图必须有画面。
    req = p.drag_to_commit(0.99)
    view = p.render_view()
    g.check("拖动到 99% 提交后视图 frame_present=True、frame_black=False",
            req["target"] == 118.8 and view["frame_present"] is True
            and view["frame_black"] is False and view["frame_index"] == 3564,
            {"request": req, "frame": view["frame"]})

    # 越界目标被 clamp 到片尾，不产生黑帧/异常。
    over = p.seek_to(125.0, reason="overshoot_test")
    g.check("超过时长的目标 125 被收敛到 120 并标记 clamped",
            over["target"] == 120.0 and over["clamped"] is True and over["requested"] == 125.0,
            over)
    end = p.on_ended()
    g.check("到达片尾 ended：图标 play、保留第 3599 最后帧且非黑",
            p.state == "ended" and p.icon == "play"
            and end["last_frame"]["frame_index"] == 3599
            and end["last_frame"]["black"] is False, end)
    g.check("片尾视图仍展示最后一帧（不是黑屏）",
            p.render_view()["frame_present"] is True and p.render_view()["frame_black"] is False,
            p.render_view()["frame"])

    # 片尾拖回中间可继续播放（与现象 3 状态机联动）。
    back = p.drag_to_commit(TWO_THIRDS_RATIO)
    g.check("片尾后拖回 80 进入 paused 且有帧",
            back["target"] == 80.0 and p.state == "paused"
            and p.render_view()["frame_black"] is False, back)
    played = p.toggle()
    g.check("片尾拖回后点击播放成功从 80 起播",
            played["action"] == "play" and played["position"] == 80.0 and p.state == "playing",
            played)

    # 降级路径：尾段 [110,120) 未缓冲且网络恢复 -> 请求分段、下载、落帧。
    d = AVSeekPlayer({"initial_position": 0.0, "missing_segments": [11]})
    req6 = d.seek_to(118.8, reason="tail_missing")
    g.check("尾段缺失时寻址进入 buffering 并请求 segment 11",
            d.state == "buffering" and d._buffering_segment == 11
            and any(pnd["index"] == 11 for pnd in d.pending_downloads),
            {"state": d.state, "segment": d._buffering_segment, "req": req6})
    held = d.render_view()
    g.check("缓冲期间回退保持最近可呈现关键帧（100s 帧），绝不黑屏",
            held["frame_black"] is False and held["frame_present"] is True
            and held["frame"]["keyframe_at"] == 100.0
            and held["frame"]["frame_index"] == 3000, held["frame"])
    done = d.wait_network()
    g.check("网络恢复后下载 segment 11 并恢复播放/落目标帧",
            done == [11] and 11 in d.video.available_segments
            and d.video.resolve(118.8)["present"] is True,
            {"done": done, "frame": d.video.resolve(118.8)})

    # 网络不可达：结构化可恢复错误 + 安全保持，不抛异常、不黑屏。
    down = AVSeekPlayer({"initial_position": 0.0, "missing_segments": [11], "network": "down"})
    down.seek_to(118.8)
    g.check("网络不可达时给出 SEGMENT_UNREACHABLE 可恢复错误且保持最后帧",
            bool(down.network_errors) and down.network_errors[0]["code"] == "SEGMENT_UNREACHABLE"
            and down.network_errors[0]["recoverable"] is True
            and down.wait_network() == [] and down.render_view()["frame_black"] is False,
            down.network_errors)

    legacy = legacy_end_black()
    g.set_legacy(legacy)
    g.check("对照：旧近尾寻址返回黑屏/无帧", legacy["black"] and legacy["video_frame"] is None,
           legacy)
    g.set_evidence(near_end_rows=rows, frame_118_8=f118, degraded_download=done)
    return g.report()


def _group_lifecycle() -> Dict[str, Any]:
    g = _Checks("i0_lifecycle", "生命周期与确定性", "批量入口/事件回放/确定性/JSON",
                "同一引擎支持事件脚本回放；重复运行结果哈希一致；全部可 JSON 序列化")
    custom = run_event_script([
        {"type": "play"}, {"type": "pause"},
        {"type": "drag_commit", "ratio": TWO_THIRDS_RATIO},
        {"type": "seek_result", "gen": 1, "position": 80},
        {"type": "toggle"}, {"type": "advance", "seconds": 1.0},
    ], {"initial_position": CANONICAL_START_POSITION})
    g.check("自定义事件脚本 6 个事件全部回放", custom["ok"] and custom["event_count"] == 6,
            {"event_count": custom["event_count"]})
    g.check("自定义脚本最终落在 81s 且单一音源/零偏差",
            custom["final"]["thumb_position"] == 81.0
            and custom["invariants"]["single_source"]
            and custom["invariants"]["zero_av_drift"],
            {"final": custom["final"]["thumb_position"], "invariants": custom["invariants"]})

    reports_a = [run_incident(i) for i in range(1, 7)]
    reports_b = [run_incident(i) for i in range(1, 7)]
    h1 = canonical_hash(reports_a)
    h2 = canonical_hash(reports_b)
    g.check("六个场景重复运行结果哈希一致（确定性）", h1 == h2 and len(h1) == 64,
            {"hash1": h1, "hash2": h2})
    all_json_ok = True
    json_error = ""
    try:
        json.dumps(reports_a + [custom], ensure_ascii=False, default=str)
        json.dumps(custom, ensure_ascii=False, default=str)
    except Exception as exc:  # noqa: BLE001
        all_json_ok = False
        json_error = f"{type(exc).__name__}: {exc}"
    g.check("自检报告与回放结果均可 JSON 序列化", all_json_ok, json_error)

    # 脏配置/脏事件不炸引擎。
    safe = True
    detail = ""
    try:
        for junk in (None, {}, {"duration": "garbage", "fps": -3, "rate": "x"},
                     {"duration": 120, "cues": [None, "bad", [1], {"start": "a"}]}):
            p = AVSeekPlayer(junk)
            p.replay([{"type": "weird"}, {"type": "seek", "position": object()},
                      {"type": "advance", "seconds": None}])
    except Exception as exc:  # noqa: BLE001
        safe = False
        detail = f"{type(exc).__name__}: {exc}"
    g.check("脏配置/脏事件下引擎不抛异常", safe, detail)
    g.set_evidence(deterministic_hash=h1)
    return g.report()


def run_incident(incident: int, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """运行第 ``incident`` (1..6) 个工单场景，返回带逐条断言的报告。

    ``overrides`` 仅用于在同一规范场景上覆盖配置（当前六个场景使用内置规范数据；
    保留参数以便批量入口传入 options）。
    """
    runners: Dict[int, Callable[[], Dict[str, Any]]] = {
        1: _group_incident_1,
        2: _group_incident_2,
        3: _group_incident_3,
        4: _group_incident_4,
        5: _group_incident_5,
        6: _group_incident_6,
    }
    if incident not in runners:
        return {"ok": False, "label": CATEGORY_NAMES.index("需复核"),
                "incident": incident, "error": f"unknown incident {incident}",
                "checks": [], "check_count": 0, "passed_count": 0, "status": "fail"}
    report = runners[incident]()
    if overrides:
        report["options_overrides"] = jsonable(overrides)
    report["ok"] = report["status"] == "pass"
    report["schema"] = SCHEMA_VERSION
    return report


def run_all_checks() -> Dict[str, Any]:
    """运行全部六组修复场景 + 生命周期组，返回汇总报告（确定性）。"""
    groups = [run_incident(i) for i in range(1, 7)] + [_group_lifecycle()]
    total = sum(g["check_count"] for g in groups)
    passed = sum(g["passed_count"] for g in groups)
    failed = [c["name"] for g in groups for c in g["checks"] if not c["ok"]]
    report = {
        "ok": passed == total and total > 0,
        "schema": SCHEMA_VERSION,
        "check_count": total,
        "passed_count": passed,
        "failed_count": total - passed,
        "failed_checks": failed,
        "group_count": len(groups),
        "all_groups_pass": all(g["status"] == "pass" for g in groups),
        "groups": groups,
        "hash": canonical_hash([{k: g[k] for k in ("key", "status", "checks")} for g in groups]),
    }
    return jsonable(report)


def _print_human(report: Dict[str, Any]) -> None:
    for group in report["groups"]:
        print(f"\n===== {group['key']} {group['title']} =====")
        for check in group["checks"]:
            mark = "[PASS]" if check["ok"] else "[FAIL]"
            line = f"{mark} {check['name']}"
            if not check["ok"] and check.get("detail") not in (None, "", []):
                line += f" :: {str(check['detail'])[:300]}"
            print(line)
    print(f"\n===== {report['passed_count']}/{report['check_count']} checks passed, "
          f"{report['failed_count']} failed, {report['group_count']} groups =====")
    if report["ok"]:
        print("ALL AV-SEEK CHECKS PASSED")
    else:
        print("FAILED:", report["failed_checks"])


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python3 -m desktop.avseek check [--json]`` 自检入口。"""
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "check"
    as_json = "--json" in args or command == "json"
    if command in ("check", "selfcheck", "all", "json"):
        report = run_all_checks()
        if as_json or command == "json":
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        else:
            _print_human(report)
        return 0 if report["ok"] else 1
    if command in ("demo",):
        for i in range(1, 7):
            r = run_incident(i)
            print(f"[{r['status']}] incident {i} label={r['label']} "
                  f"{r['passed_count']}/{r['check_count']} {r['title']}")
        return 0
    print(f"未知子命令: {command}；可选 check|--json|demo")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
