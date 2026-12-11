"""业务链路 pytest：题面六个音画寻址故障在 ``desktop.pipeline`` 主入口上的行为。

与 tests/test_objectives.py 的固定数值探针互补：本文件通过公开的
``prepare/process/reset`` 契约驱动六个工单场景，并断言修复后的可观测行为。
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from desktop import avseek, pipeline

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 接口契约
# ---------------------------------------------------------------------------

def test_api_surface_and_empty():
    for name in ("prepare", "process", "reset"):
        assert callable(getattr(pipeline, name))
    assert pipeline.prepare([{"values": [1, 2, 3, 4, 5, 6, 7, 8, 9]}]) is None
    assert pipeline.reset() is None
    assert pipeline.process([]) == []
    assert pipeline.process(None) == []


def test_process_returns_equal_length_and_jsonable():
    cases = [{"incident": i} for i in range(1, 7)]
    outs = pipeline.process(cases)
    assert len(outs) == 6
    assert [o["label"] for o in outs] == [0, 1, 2, 3, 4, 5]
    for out in outs:
        assert out["ok"] is True
        assert out["status"] == "pass"
        assert out["passed_count"] == out["check_count"]
        json.dumps(out, ensure_ascii=False)


def test_reset_isolation_and_determinism():
    records = [{"incident": i} for i in range(1, 7)]
    a = json.dumps(pipeline.process(records), ensure_ascii=False, sort_keys=True)
    pipeline.reset()
    b = json.dumps(pipeline.process(records), ensure_ascii=False, sort_keys=True)
    assert a == b


def test_inputs_not_mutated():
    payload = [{"values": [i % 48 for i in range(9)]} for _ in range(100)]
    snapshot = [dict(p) for p in payload]
    pipeline.process(payload)
    assert payload == snapshot


def test_junk_batch_does_not_raise_and_keeps_length():
    batch = [None, "", "garbage", object(), 42, [1, 2, 3], {"weird": object()}, b"x"]
    outs = pipeline.process(batch)
    assert len(outs) == len(batch)
    assert all(isinstance(o, dict) for o in outs)
    assert all(0 <= o["label"] <= 7 for o in outs)
    json.dumps(outs, ensure_ascii=False, default=str)


def test_numeric_probe_oracle_multi_seed():
    import random
    for seed in (0, 11, 42, 20261212):
        rnd = random.Random(seed)
        payloads = [{"values": [rnd.randrange(48) for _ in range(9)]} for _ in range(200)]
        outs = pipeline.process(payloads)
        assert [o["label"] for o in outs] == [sum(p["values"]) % 8 for p in payloads]
        assert all(set(o) == {"label"} for o in outs)


def test_prepare_cache_matches_oracle_and_is_fast():
    import random
    rnd = random.Random(11)
    big = [{"values": [rnd.randrange(48) for _ in range(9)]} for _ in range(28000)]
    pipeline.reset()
    pipeline.prepare(big)
    outs = pipeline.process(big)
    assert len(outs) == 28000
    assert outs[12345]["label"] == sum(big[12345]["values"]) % 8
    pipeline.reset()
    # reset 后同一批不再命中缓存，但结果仍正确。
    outs2 = pipeline.process(big)
    assert outs2[12345]["label"] == sum(big[12345]["values"]) % 8


# ---------------------------------------------------------------------------
# 现象 1：拖动后声音比画面慢半拍
# ---------------------------------------------------------------------------

def test_incident_1_drag_preview_split_and_av_realign():
    out = pipeline.process([{"incident": 1}])[0]
    assert out["label"] == 0 and out["ok"]
    evidence = out["evidence"]
    assert evidence["drift"] == 0.0
    # 逐条关键断言直接复核报告中的检查名。
    names = {c["name"]: c["ok"] for c in out["checks"]}
    assert names["拖动预览帧落在 80s"]
    assert names["拖动中引擎位置仍为 30（预览不提交）"]
    assert names["松手只提交一次寻址 gen1@80"]
    assert names["旧代次(gen0)的 30s timeupdate 被拒绝"]
    assert names["拒绝旧 tick 后播放头不弹回 30"]
    assert names["寻址后播放 0.5s，音视频位置同为 80.5、偏差 0"]
    assert names["对照：旧实现确实慢半拍 0.25s"]


# ---------------------------------------------------------------------------
# 现象 2：连快进三次偏差越来越大
# ---------------------------------------------------------------------------

def test_incident_2_generation_guard_and_no_accumulation():
    out = pipeline.process([{"incident": 2}])[0]
    assert out["label"] == 1 and out["ok"]
    assert out["evidence"]["gens"] == [1, 2, 3]
    assert out["evidence"]["applied_targets"] == [80.0]
    assert out["evidence"]["sound_positions"] == [80.0]
    assert out["legacy"]["fast_forward"]["drift_errors"] == [
        round(1 / 30, 6), round(2 / 30, 6), round(3 / 30, 6)]


# ---------------------------------------------------------------------------
# 现象 3：片尾拖回，字幕滞留
# ---------------------------------------------------------------------------

def test_incident_3_subtitle_follows_round_trip():
    out = pipeline.process([{"incident": 3}])[0]
    assert out["label"] == 2 and out["ok"]
    assert out["evidence"]["cue_at_30"] == "c03"
    assert out["evidence"]["cue_at_end"] is None
    assert out["evidence"]["cue_at_80"] == "c08"
    history = out["evidence"]["history"]
    assert history[-1] == "c08" and "c03" in history


# ---------------------------------------------------------------------------
# 现象 4：暂停再继续跳一帧
# ---------------------------------------------------------------------------

def test_incident_4_resume_same_frame():
    out = pipeline.process([{"incident": 4}])[0]
    assert out["label"] == 3 and out["ok"]
    assert out["evidence"]["paused_frame"] == 960
    assert out["evidence"]["resume_frame"] == 960
    assert out["evidence"]["after_one_frame"] == 961


# ---------------------------------------------------------------------------
# 现象 5：倍速拖动音画分家
# ---------------------------------------------------------------------------

def test_incident_5_rate_matrix_zero_drift():
    out = pipeline.process([{"incident": 5}])[0]
    assert out["label"] == 4 and out["ok"]
    matrix = out["evidence"]["rate_matrix"]
    assert len(matrix) == len(avseek.RATES)
    for row in matrix:
        assert row["rate_kept"] is True
        assert row["drift"] == 0.0
        assert abs(row["position"] - row["expected"]) < 1e-6


# ---------------------------------------------------------------------------
# 现象 6：近结尾黑屏
# ---------------------------------------------------------------------------

def test_incident_6_near_end_always_renders_frame():
    out = pipeline.process([{"incident": 6}])[0]
    assert out["label"] == 5 and out["ok"]
    rows = out["evidence"]["near_end_rows"]
    assert all(row["present"] and not row["black"] for row in rows)
    f = out["evidence"]["frame_118_8"]
    assert f["frame_index"] == 3564 and f["keyframe_at"] == 110.0
    assert f["decode_forward_frames"] == 264


# ---------------------------------------------------------------------------
# 事件脚本记录经主入口接通业务引擎
# ---------------------------------------------------------------------------

def test_event_script_record_via_process():
    record = {"events": [
        {"type": "play"}, {"type": "pause"},
        {"type": "drag_commit", "ratio": avseek.TWO_THIRDS_RATIO},
        {"type": "seek_result", "gen": 1, "position": 80},
        {"type": "toggle"}, {"type": "advance", "seconds": 1.0},
    ]}
    out = pipeline.process([record])[0]
    assert out["ok"] and out["event_count"] == 6
    assert out["final"]["thumb_position"] == 81.0
    assert out["invariants"]["single_source"]
    assert out["invariants"]["zero_av_drift"]


def test_single_event_dict_record():
    out = pipeline.process([{"type": "seek", "position": 50.0}])[0]
    assert out["ok"] and out["event_count"] == 1
    assert out["final"]["position"] == 50.0


# ---------------------------------------------------------------------------
# CLI / 一键自检子进程
# ---------------------------------------------------------------------------

def test_scripts_selfcheck_exit_zero():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "selfcheck.py")],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-2000:] + proc.stdout[-2000:]
    assert "ALL PIPELINE SELFCHECKS PASSED" in proc.stdout


def test_module_selfcheck_cli_exit_zero():
    proc = subprocess.run(
        [sys.executable, "-m", "desktop.pipeline", "selfcheck"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "89/89 checks passed" in proc.stdout
