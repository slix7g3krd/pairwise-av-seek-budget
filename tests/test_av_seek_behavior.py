"""独立行为测试：直接驱动 ``desktop.avseek`` 的公开引擎类，按题面六条
故障现象重新构造场景并独立核算数值；不依赖 run_all_checks 的自报结论。

运行：python3 -m pytest tests/test_av_seek_behavior.py -q
"""
import math

import pytest

from desktop import avseek as mod
from desktop.avseek import (
    AVSeekPlayer, SubtitleTrack, VideoTrack, SeekBudget,
    TWO_THIRDS_RATIO, CANONICAL_TARGET_2_3, FRAME_DT, FPS, DURATION,
    DEFAULT_CUES, run_event_script,
)


# ---------------------------------------------------------------------------
# 0. 常量与数据口径
# ---------------------------------------------------------------------------

def test_canonical_constants():
    assert DURATION == 120.0
    assert CANONICAL_TARGET_2_3 == 80.0
    assert round(DURATION * TWO_THIRDS_RATIO, 6) == 80.0
    assert FPS == 30.0
    assert len(DEFAULT_CUES) == 12
    assert next(c for c in DEFAULT_CUES if c.cid == "c03").start == 26.0
    assert next(c for c in DEFAULT_CUES if c.cid == "c08").start == 78.0


def test_config_tolerates_garbage():
    cfg = mod.normalize_config({"duration": "bad", "fps": -9, "rate": "x"})
    assert cfg["duration"] == 120.0 and cfg["fps"] == 30 and cfg["rate"] == 1.0
    assert cfg["warnings"]
    cfg2 = mod.normalize_config(None)
    assert cfg2["initial_position"] == 30.0


# ---------------------------------------------------------------------------
# 1. 拖动按预览分离：2/3 = 80s，松手一次寻址，旧 tick 拒绝不弹回
# ---------------------------------------------------------------------------

def test_drag_preview_split_independent_numbers():
    p = AVSeekPlayer({"initial_position": 30.0})
    assert p.position == 30.0
    p.begin_drag()
    frame = p.update_drag(TWO_THIRDS_RATIO)
    assert abs(frame["position"] - 80.0) < 1e-9
    view = p.render_view()
    assert view["thumb_position"] == 80.0 and view["mode"] == "drag_preview"
    assert p.position == 30.0  # 引擎锚点未被预览改动
    commit = p.commit_drag()
    assert commit["gen"] == 1 and commit["target"] == 80.0
    assert len(p.seek_requests) == 1
    assert p.render_view()["thumb_position"] == 80.0
    assert p.position == 80.0 and p.video_pos == 80.0 and p.audio_pos == 80.0

    stale = p.on_timeupdate(30.0, generation=0)
    assert stale["accepted"] is False and stale["reason"] == "stale_generation"
    assert p.position == 80.0
    assert p.deliver_seek_result(1, 80.0)["applied"] is True
    p.play()
    tick = p.advance(1.0)
    assert tick["position"] == 81.0 and tick["drift"] == 0.0


def test_drag_cancel_restores_anchor():
    p = AVSeekPlayer({"initial_position": 30.0})
    p.begin_drag()
    p.update_drag(0.9)
    out = p.cancel_drag()
    assert out["cancelled"] is True and p.position == 30.0
    assert p.render_view()["mode"] == "committed"


# ---------------------------------------------------------------------------
# 2. 代次预算：三拖 1/2/3，旧结果乱序/迟到均丢弃，单一声音
# ---------------------------------------------------------------------------

def test_triple_drag_generation_semantics():
    p = AVSeekPlayer({"initial_position": 30.0})
    gens = [p.drag_to_commit(position=t)["gen"] for t in (40.0, 60.0, 80.0)]
    assert gens == [1, 2, 3]
    assert p.seek_requests[0]["status"] == "superseded"
    assert p.seek_requests[1]["status"] == "superseded"
    assert p.deliver_seek_result(1, 40.0)["applied"] is False
    assert p.deliver_seek_result(2, 60.0)["applied"] is False
    ok = p.deliver_seek_result(3, 80.0)
    assert ok["applied"] is True and p.applied_targets == [80.0]
    assert p.deliver_seek_result(2, 60.0)["applied"] is False
    assert [s["gen"] for s in p.stale_results] == [1, 2, 2]
    assert [e["position"] for e in p.sound_events] == [80.0]
    assert p.audio.active_count() <= 1 and p.source_instances == 1
    assert p.max_av_drift == 0.0


def test_seek_budget_generation_registry():
    budget = SeekBudget()
    gens = [budget.open(float(t))["gen"] for t in (10, 20, 30, 40)]
    assert gens == [1, 2, 3, 4]
    pending = [r for r in budget.requests if r["status"] == "pending"]
    assert [r["gen"] for r in pending] == [4]  # 任意时刻只有最新寻址代表意图
    assert budget.superseded_count == 3
    assert budget.requests[0]["superseded_by"] == 2
    budget.mark_applied(4)
    assert budget.get(4)["status"] == "applied"


def test_three_fast_forwards_are_absolute_and_exact():
    p = AVSeekPlayer({"initial_position": 30.0})
    targets = [p.fast_forward(10.0)["target"] for _ in range(3)]
    assert targets == [40.0, 50.0, 60.0]
    assert p.position == 60.0  # 提交即重锚，无增量累积


def test_legacy_triple_drift_grows():
    leg = mod.legacy_three_fast_forward()
    assert leg["drift_errors"] == [pytest.approx(1 / 30, abs=1e-6),
                                    pytest.approx(2 / 30, abs=1e-6),
                                    pytest.approx(3 / 30, abs=1e-6)]
    assert leg["drift_grows_each_time"] is True
    storm = mod.legacy_triple_drag_results()
    assert storm["final_position"] == 40.0 and storm["final_error_seconds"] == 40.0
    assert storm["max_concurrent_voices"] == 3


# ---------------------------------------------------------------------------
# 3. 字幕随寻址往返
# ---------------------------------------------------------------------------

def test_subtitle_track_binary_search_and_seek():
    track = SubtitleTrack(DEFAULT_CUES)
    assert track.active_at(30.0)[0].cid == "c03"
    assert track.active_at(80.0)[0].cid == "c08"
    assert track.active_at(120.0) == []
    snap = track.seek(80.0)
    assert snap["cue_id"] == "c08"
    assert track.rendered.cid == "c08"


def test_end_to_back_subtitle_round_trip():
    p = AVSeekPlayer({"initial_position": 30.0})
    assert p.subtitles.snapshot(30.0)["cue_id"] == "c03"
    # 直接走到结尾
    p.play()
    for _ in range(200):
        adv = p.advance(1.0)
        if adv.get("ended"):
            break
    assert p.state == "ended" and p.position == 120.0
    assert p.subtitles.snapshot(120.0)["cue_id"] is None
    p.drag_to_commit(TWO_THIRDS_RATIO)
    assert p.state == "paused" and p.icon == "play"
    assert p.subtitles.snapshot(80.0)["cue_id"] == "c08"
    assert p.render_view()["subtitle"]["cue_id"] == "c08"
    # 旧字幕模型对照
    leg = mod.legacy_subtitle_stale_roundtrip()
    assert leg["stale"] is True and leg["cue_after_end_and_back"] == "c03"


# ---------------------------------------------------------------------------
# 4. 暂停/恢复帧精确
# ---------------------------------------------------------------------------

def test_pause_resume_does_not_jump_frame():
    p = AVSeekPlayer({"initial_position": 30.0})
    p.play()
    p.advance(2.0)
    paused = p.pause()
    assert paused["paused_frame_index"] == 960
    assert p.advance(300.0)["moved_media"] == 0.0
    resume = p.toggle()
    assert resume["action"] == "play"
    assert resume["position"] == 32.0
    assert resume["resume_frame_index"] == 960
    assert p.video.frame_index_at(p.position) == 960
    step = p.advance(FRAME_DT)
    assert step["frame_index"] == 961
    assert abs(step["position"] - (32.0 + FRAME_DT)) < 1e-6


def test_legacy_resume_jumps_one_frame():
    leg = mod.legacy_pause_resume_frame_jump(32.0)
    assert leg["jump_frames"] == 1
    assert leg["paused_frame_index"] == 960
    assert leg["resume_frame_index"] == 961


# ---------------------------------------------------------------------------
# 5. 倍速寻址不分裂
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rate", [0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0])
def test_rate_seek_keeps_rate_and_zero_drift(rate):
    p = AVSeekPlayer({"initial_position": 10.0, "rate": rate})
    p.play()
    p.drag_to_commit(position=50.0)
    assert p.rate == rate  # 寻址不重置倍速
    p.deliver_seek_result(p.budget.generation, 50.0)
    out = p.advance(2.0)
    expected = min(50.0 + 2.0 * rate, DURATION)
    assert abs(out["position"] - expected) < 1e-6
    assert out["video_position"] == out["audio_position"] == out["position"]
    assert out["drift"] == 0.0
    assert p.max_av_drift <= mod.LIP_SYNC_TOLERANCE


def test_rate_change_without_position_jump():
    p = AVSeekPlayer({"initial_position": 80.0, "rate": 2.0})
    p.play()
    p.advance(0.0)  # no-op
    r = p.set_rate(0.5)
    assert r["accepted"] and r["rate"] == 0.5 and p.position == 80.0
    out = p.advance(2.0)
    assert out["position"] == 81.0


def test_legacy_rate_split_is_large():
    leg = mod.legacy_rate_seek_split(rate=2.0, target=60.0, wall_seconds=10.0)
    assert leg["video_position"] == 80.0
    assert leg["audio_position"] == 70.0
    assert leg["av_split_seconds"] == 10.0


# ---------------------------------------------------------------------------
# 6. 近结尾落帧 / 不黑屏 / 结尾状态
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("t,index,kf,forward", [
    (110.0, 3300, 110.0, 0),
    (115.0, 3450, 110.0, 150),
    (118.8, 3564, 110.0, 264),
    (119.5, 3585, 110.0, 285),
    (119.99, 3599, 110.0, 299),
])
def test_video_resolve_near_end(t, index, kf, forward):
    track = VideoTrack(mod.normalize_config())
    f = track.resolve(t)
    assert f["present"] is True and f["black"] is False
    assert f["frame_index"] == index
    assert f["keyframe_at"] == kf
    assert f["decode_forward_frames"] == forward
    assert f["decode_within_budget"] is True


def test_seek_near_end_through_player_shows_frame():
    p = AVSeekPlayer({"initial_position": 0.0})
    req = p.drag_to_commit(0.99)
    assert abs(req["target"] - 118.8) < 1e-9
    view = p.render_view()
    assert view["frame_black"] is False and view["frame_present"] is True
    assert view["frame_index"] == 3564


def test_end_retains_last_frame_and_resets_icon():
    p = AVSeekPlayer({"initial_position": 118.0})
    p.play()
    out = p.advance(5.0)  # 118 + 5 -> 越过 120
    assert out["ended"] is True
    assert p.state == "ended" and p.icon == "play" and p.playing is False
    frame = p.render_view()["frame"]
    assert frame["frame_index"] == 3599 and frame["black"] is False


def test_overshoot_target_clamped():
    p = AVSeekPlayer()
    req = p.seek_to(999.0)
    assert req["target"] == 120.0 and req["clamped"] is True
    assert p.position == 120.0


def test_missing_tail_segment_recovery_and_no_black():
    p = AVSeekPlayer({"missing_segments": [11]})
    p.seek_to(118.8)
    assert p.state == "buffering" and p._buffering_segment == 11
    held = p.render_view()
    assert held["frame_black"] is False  # 回退关键帧 100s
    assert held["frame"]["keyframe_at"] == 100.0
    done = p.wait_network()
    assert done == [11]
    assert p.video.resolve(118.8)["present"] is True


def test_network_down_structured_error_safe_hold():
    p = AVSeekPlayer({"missing_segments": [11], "network": "down"})
    p.seek_to(118.8)
    assert p.network_errors[0]["code"] == "SEGMENT_UNREACHABLE"
    assert p.network_errors[0]["recoverable"] is True
    assert p.wait_network() == []
    assert p.render_view()["frame_black"] is False


def test_legacy_end_black_reproduced():
    leg = mod.legacy_end_black()
    assert leg["black"] is True and leg["video_frame"] is None


# ---------------------------------------------------------------------------
# 事件回放解释器与不变量
# ---------------------------------------------------------------------------

def test_replay_custom_script_lands_at_81():
    result = run_event_script([
        {"type": "play"}, {"type": "pause"},
        {"type": "drag_commit", "ratio": TWO_THIRDS_RATIO},
        {"type": "seek_result", "gen": 1, "position": 80},
        {"type": "toggle"}, {"type": "advance", "seconds": 1.0},
    ], {"initial_position": 30.0})
    assert result["event_count"] == 6
    assert result["final"]["thumb_position"] == 81.0
    assert result["invariants"]["single_source"]
    assert result["invariants"]["max_concurrent_voices_at_most_one"]
    assert result["invariants"]["zero_av_drift"]
    assert result["invariants"]["no_black_frame_at_final"]


def test_replay_unknown_event_and_dirty_input_safe():
    result = run_event_script([{"type": "mystery"}, {"type": "seek", "position": object()},
                              "not-a-dict", {"type": "advance", "seconds": None}])
    assert result["ok"] is True and result["event_count"] == 4
    assert any(r["type"] == "mystery" and "note" in r for r in result["events"])


def test_all_checks_report_green():
    report = mod.run_all_checks()
    assert report["ok"] is True
    assert report["passed_count"] == report["check_count"]
    assert report["failed_checks"] == []
    assert report["group_count"] == 7
