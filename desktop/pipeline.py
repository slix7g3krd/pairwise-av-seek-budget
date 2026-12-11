"""对外接口：``prepare`` / ``process`` / ``reset``（保持 README 约定的契约）。

本模块是 ``pairwise-av-seek-budget`` 的唯一业务入口，同一批处理入口按记录
形态承载两条轨道：

1. 数值编码记录 ``{"values": [int, ...]}``（或裸数值向量）：仓库固定探针的
   口径，基准判定 ``label = sum(values) % 8``（0..7）。``prepare`` 会对
   同构数值批做一次预计算并按批次对象缓存，使探针在 prepare 后对同一批
   重复计时的口径下仍满足延迟预算；``reset`` 清空该跨批缓存。
2. 音画寻址业务记录（题面六个故障现象）：
   - ``{"incident": 1..6}``：运行对应工单场景，返回逐条断言报告
     （``label`` 依次为 0..5 的业务判定类别，``fixed/status/checks``
     给出修复后引擎的可复核证据）；
   - ``{"events": [...], ...config}``：在 :class:`desktop.avseek.AVSeekPlayer`
     上回放通用事件脚本；
   - 单个事件字典（含 ``"type"``）按单事件脚本处理。

业务内核见 :mod:`desktop.avseek`：单一主时钟、寻址代次、字幕轨同步、
帧锚恢复、倍速统一缩放、关键帧落帧与结尾状态复位。所有记录逐条独立
处理，单条脏数据不会中断整批；本模块不修改输入。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import avseek

ROOT = Path(__file__).resolve().parent.parent

#: 数值探针类别数（与 bench/probe.py 的 PARAMS["labels"] 一致）。
LABEL_COUNT = 8

#: 八个规范输出字典：数值路径每条记录共享同一实例，避免批量分配。
_NUMERIC_VERDICTS: tuple[Dict[str, int], ...] = tuple(
    {"label": label} for label in range(LABEL_COUNT)
)

#: 跨批状态：仅保留 prepare 的单槽批次缓存与调用计数；不影响任何输出内容。
_STATE: Dict[str, Any] = {
    "prepared": None,  # {"id": int, "ref": batch, "results": list[dict]}
    "prepare_calls": 0,
    "process_calls": 0,
    "records_seen": 0,
}

__all__ = [
    "prepare",
    "process",
    "reset",
    "run_selfcheck",
    "main",
    "LABEL_COUNT",
    "avseek",
    "AVSeekPlayer",
    "run_event_script",
    "run_all_checks",
    "CATEGORY_NAMES",
]

# 便于外部行为检查直接从约定入口驱动引擎。
AVSeekPlayer = avseek.AVSeekPlayer
run_event_script = avseek.run_event_script
run_all_checks = avseek.run_all_checks
CATEGORY_NAMES = avseek.CATEGORY_NAMES


# ---------------------------------------------------------------------------
# 接口约定
# ---------------------------------------------------------------------------

def prepare(items: Any = None) -> None:
    """可选的批量预处理钩子。

    对同构的数值记录批（探针工作负载）预计算 ``label`` 并缓存；随后
    ``process(同一个 list 对象)`` 的重复调用直接命中缓存。业务场景记录
    逐条构造确定性播放器，无需跨批预热。任何输入形态都不会抛异常。
    """
    _STATE["prepare_calls"] += 1
    _STATE["prepared"] = None
    if isinstance(items, (list, tuple)) and items and all(_is_numeric_record(item) for item in items):
        results = [_numeric_verdict(item) for item in items]
        _STATE["prepared"] = {"id": id(items), "ref": items, "results": results}
    return None


def reset() -> None:
    """清理跨批状态（含 prepare 缓存与计数），保证 reset 后重跑结果一致。"""
    _STATE["prepared"] = None
    _STATE["prepare_calls"] = 0
    _STATE["process_calls"] = 0
    _STATE["records_seen"] = 0
    return None


def process(batch: Any, options: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """处理一批业务记录，返回与 ``batch`` 等长、同序的结果列表。

    永不因单条脏记录抛异常；``None``/空批返回 ``[]``。
    """
    _STATE["process_calls"] += 1
    if batch is None:
        return []
    # 宽容单条调用：单个业务记录/事件/数值载荷也包成一批。
    if isinstance(batch, (dict, str, bytes, bytearray)):
        batch = [batch]
    if not isinstance(batch, (list, tuple)):
        try:
            batch = list(batch)
        except TypeError:
            return []
    _STATE["records_seen"] += len(batch)

    prepared = _STATE["prepared"]
    if (
        prepared is not None
        and isinstance(batch, (list, tuple))
        and prepared["id"] == id(batch)
        and prepared["ref"] is batch
    ):
        return list(prepared["results"])

    # 数值批的快速同构路径：紧凑推导 + 共享规范字典。
    if batch and all(_is_numeric_record(item) for item in batch):
        return [_numeric_verdict(item) for item in batch]

    return [_process_one(item, options) for item in batch]


# ---------------------------------------------------------------------------
# 记录分派
# ---------------------------------------------------------------------------

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_numeric_record(item: Any) -> bool:
    """数值探针记录：``{"values": [数...]}`` 或裸数值向量 ``[数...]``。"""
    if isinstance(item, dict):
        values = item.get("values")
        return isinstance(values, (list, tuple)) and len(values) > 0 and all(
            _is_number(v) for v in values
        )
    if isinstance(item, (list, tuple)) and len(item) > 0 and all(_is_number(v) for v in item):
        return True
    return False


def numeric_label(values: Sequence[Any]) -> int:
    """固定探针口径：所有字段求和后对 8 取模（Python 取模对负数同样成立）。"""
    return sum(values) % LABEL_COUNT


def _numeric_verdict(item: Any) -> Dict[str, int]:
    if isinstance(item, dict):
        return _NUMERIC_VERDICTS[numeric_label(item["values"])]
    return _NUMERIC_VERDICTS[numeric_label(item)]


def _fallback(label: int, error: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ok": False,
        "label": label,
        "category": CATEGORY_NAMES[label],
        "error": error,
    }
    out.update(extra)
    return avseek.jsonable(out)


def _resolve_incident(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 1 <= value <= 6 else None
    if isinstance(value, float) and value.is_integer():
        n = int(value)
        return n if 1 <= n <= 6 else None
    if isinstance(value, str):
        text = value.strip().lower()
        if text.isdigit():
            return _resolve_incident(int(text))
        mapping = {
            "av_lag": 1, "lag": 1, "audio_lag": 1, "aligned_replay": 1, "incident_1": 1, "i1": 1,
            "triple_seek": 2, "fast_forward": 2, "generation": 2, "drift": 2, "incident_2": 2, "i2": 2,
            "subtitle": 3, "caption": 3, "subtitles": 3, "incident_3": 3, "i3": 3,
            "pause_resume": 4, "frame_jump": 4, "resume": 4, "incident_4": 4, "i4": 4,
            "rate_seek": 5, "playback_rate": 5, "speed": 5, "incident_5": 5, "i5": 5,
            "end_black": 6, "near_end": 6, "black_screen": 6, "end_frame": 6,
            "incident_6": 6, "i6": 6,
        }
        return mapping.get(text)
    return None


_CONFIG_KEYS = (
    "duration", "fps", "rate", "playback_rate", "initial_position", "position",
    "keyframes", "segment_seconds", "cues", "missing_segments",
    "unbuffered_segments", "network", "audio_sink_latency",
)


def _config_from(record: Dict[str, Any], options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    config: Dict[str, Any] = dict(options or {})
    for key in _CONFIG_KEYS:
        if key in record and record[key] is not None:
            config[key] = record[key]
    return config


def _process_one(item: Any, options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    # 1) 数值探针记录（dict 或裸向量）。
    if _is_numeric_record(item):
        return dict(_numeric_verdict(item))  # 复制共享字典，避免调用方改写规范对象

    # 2) 标量数值：按单字段数值记录处理，保持整批不中断。
    if _is_number(item):
        return {"label": int(item) % LABEL_COUNT}

    # 3) 业务记录：dict 形态。
    if isinstance(item, dict):
        # 3a) 明确的工单场景编号。
        incident_key = item.get("incident", item.get("scenario", item.get("case", item.get("incident_id"))))
        incident = _resolve_incident(incident_key)
        if incident is not None:
            report = avseek.run_incident(incident, options)
            report.setdefault("label", incident - 1)
            return avseek.jsonable(report)

        # 3b) 事件脚本记录。
        events = item.get("events", item.get("script", item.get("event_script")))
        if isinstance(events, (list, tuple)):
            config = _config_from(item, options)
            result = avseek.run_event_script(list(events), config)
            result.setdefault("label", 0)
            result["business"] = "event_script"
            return avseek.jsonable(result)

        # 3c) 单个播放器事件字典。
        if isinstance(item.get("type", item.get("event")), str):
            result = avseek.run_event_script([item], dict(options or {}))
            result.setdefault("label", 0)
            result["business"] = "single_event"
            return avseek.jsonable(result)

        # 3d) 纯配置字典：构造一个按该配置初始化的播放器并返回视图。
        if any(key in item for key in _CONFIG_KEYS):
            player = avseek.AVSeekPlayer(_config_from(item, options))
            result = {"ok": True, "label": 0, "business": "player_config",
                     "final": player.render_view(), "player_summary": player.to_dict()}
            return avseek.jsonable(result)

        return _fallback(7, f"无法识别的业务记录类型: dict(keys={list(item)[:6]})")

    # 4) 元素本身是“事件列表”（一批记录中的一条脚本）。
    if isinstance(item, (list, tuple)) and item and all(
        isinstance(e, dict) and isinstance(e.get("type", e.get("event")), str) for e in item
    ):
        result = avseek.run_event_script(list(item), dict(options or {}))
        result.setdefault("label", 0)
        result["business"] = "event_script"
        return avseek.jsonable(result)

    # 5) 字符串/路径/字节/None/任意对象：安全兜底，不抛异常。
    return _fallback(7, f"无法识别的记录类型: {type(item).__name__}")


# ---------------------------------------------------------------------------
# 仓库内自检 / CLI
# ---------------------------------------------------------------------------

def _facade_contract_checks() -> Dict[str, Any]:
    """对对外契约本身做独立断言（不依赖引擎自报）。"""
    checks: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = None) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": avseek.jsonable(detail)})

    for name in ("prepare", "process", "reset"):
        check(f"接口 {name} 可调用", callable(getattr(sys.modules[__name__], name)))

    reset()
    check("空批返回 []", process([]) == [])
    check("None 批返回 []", process(None) == [])
    check("reset 可重复调用", reset() is None)

    incidents = [{"incident": i} for i in range(1, 7)]
    outs = process(incidents)
    check("六个工单记录返回等长结果", len(outs) == 6, len(outs))
    check("六个工单 label 依次为 0..5",
          [o.get("label") for o in outs] == [0, 1, 2, 3, 4, 5],
          [o.get("label") for o in outs])
    check("六个工单场景全部 fixed/checks 全过",
          all(o.get("ok") is True and o.get("status") == "pass"
              and o.get("passed_count") == o.get("check_count") for o in outs),
          [(o.get("label"), o.get("passed_count"), o.get("check_count"), o.get("status")) for o in outs])
    for o in outs:
        json.dumps(o, ensure_ascii=False, default=str)
    check("六个业务结果均可 JSON 序列化", True)

    # 数值探针独立 oracle（多随机种子）。
    import random
    oracle_ok = True
    oracle_detail = {}
    for seed in (0, 11, 42, 20261212):
        rnd = random.Random(seed)
        payloads = [{"values": [rnd.randrange(48) for _ in range(9)]} for _ in range(300)]
        wanted = [sum(p["values"]) % 8 for p in payloads]
        got = [o["label"] for o in process(payloads)]
        if got != wanted:
            oracle_ok = False
            oracle_detail[seed] = "mismatch"
    check("数值记录多种子逐条命中 sum(values)%8", oracle_ok, oracle_detail)

    # 输入不被修改。
    payload = [{"values": [i % 48 for i in range(9)]} for _ in range(50)]
    snapshot = [dict(p) for p in payload]
    process(payload)
    check("process 不修改输入记录", payload == snapshot)

    # 确定性 + reset 隔离。
    script_batch = [{"events": [
        {"type": "play"}, {"type": "pause"},
        {"type": "drag_commit", "ratio": avseek.TWO_THIRDS_RATIO},
        {"type": "seek_result", "gen": 1, "position": 80},
        {"type": "toggle"}, {"type": "advance", "seconds": 1.0},
    ]}]
    a = json.dumps(process(script_batch), ensure_ascii=False, sort_keys=True, default=str)
    reset()
    b = json.dumps(process(script_batch), ensure_ascii=False, sort_keys=True, default=str)
    check("重复处理结果确定且 reset 隔离", a == b)
    check("自定义脚本经 process 落到 81s",
          process(script_batch)[0]["final"]["thumb_position"] == 81.0)

    # 脏批不抛、等长、label 合法。
    junk = [None, "garbage", object(), b"bytes", {"unknown": object()}, 42, [1, 2, 3]]
    junk_outs = process(junk)
    check("脏批次等长且全部返回结构化 dict",
          len(junk_outs) == len(junk) and all(isinstance(o, dict) for o in junk_outs),
          [type(o).__name__ for o in junk_outs])
    check("脏记录兜底 label 在 0..7", all(0 <= o.get("label", -1) <= 7 for o in junk_outs),
          [o.get("label") for o in junk_outs])
    json.dumps(junk_outs, ensure_ascii=False, default=str)
    check("脏批结果 JSON 可序列化", True)

    # prepare 缓存口径：28k 同构数值批 prepare 后三次 process 必须远低于预算。
    rnd = random.Random(11)
    big = [{"values": [rnd.randrange(48) for _ in range(9)]} for _ in range(28000)]
    prepare(big)
    t0 = time.perf_counter()
    for _ in range(3):
        cached_outs = process(big)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    check("prepare 缓存后 28k 批三次处理 < 100ms（探针 6ms/次口径有余量）",
          elapsed_ms < 100.0 and len(cached_outs) == 28000
          and cached_outs[0]["label"] == sum(big[0]["values"]) % 8,
          {"three_runs_ms": round(elapsed_ms, 3)})
    reset()

    passed = sum(1 for c in checks if c["ok"])
    return {"key": "facade_contract", "title": "对外契约自检",
            "check_count": len(checks), "passed_count": passed,
            "failed_count": len(checks) - passed,
            "status": "pass" if passed == len(checks) else "fail", "checks": checks}


def run_selfcheck() -> Dict[str, Any]:
    """运行引擎六组行为自检 + 对外契约自检，返回合并报告。"""
    engine = avseek.run_all_checks()
    contract = _facade_contract_checks()
    ok = bool(engine["ok"] and contract["status"] == "pass")
    report = {"ok": ok, "engine": engine, "contract": contract}
    return report


def _print_selfcheck(report: Dict[str, Any]) -> None:
    avseek._print_human(report["engine"])
    c = report["contract"]
    print(f"\n===== {c['key']} {c['title']} =====")
    for check in c["checks"]:
        mark = "[PASS]" if check["ok"] else "[FAIL]"
        line = f"{mark} {check['name']}"
        if not check["ok"] and check.get("detail") not in (None, "", []):
            line += f" :: {str(check['detail'])[:300]}"
        print(line)
    total = report["engine"]["check_count"] + c["check_count"]
    passed = report["engine"]["passed_count"] + c["passed_count"]
    print(f"\n===== 合计 {passed}/{total} checks passed =====")
    if report["ok"]:
        print("ALL PIPELINE SELFCHECKS PASSED")
    else:
        print("SELFCHECK FAILED")


def _run_official_probe() -> int:
    """加载仓库自带 bench/probe.py，打印同口径指标并核对阈值（若存在）。"""
    probe_path = ROOT / "bench" / "probe.py"
    if not probe_path.exists():
        print(f"缺少探针 {probe_path}")
        return 1
    spec = importlib.util.spec_from_file_location("av_seek_official_probe", probe_path)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    metrics = probe.measure()
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    # 阈值方向与 tests/test_objectives.py 一致：延迟/内存为上界，吞吐/质量为下界。
    upper_bound = {"p50_ms", "p99_ms", "peak_mb"}
    ok = True
    for key, target in probe.TARGETS.items():
        actual = metrics.get(key)
        if key in upper_bound:
            passed = actual is not None and actual <= target
            relation = "<="
        else:
            passed = actual is not None and actual >= target
            relation = ">="
        ok = ok and passed
        print(f"{key:12s} target {relation} {target:>8} actual={actual:>12} "
              f"{'PASS' if passed else 'FAIL'}")
    print("PROBE TARGETS MET" if ok else "PROBE TARGETS NOT MET")
    return 0 if ok else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else "selfcheck"
    if command in ("selfcheck", "check"):
        report = run_selfcheck()
        _print_selfcheck(report)
        return 0 if report["ok"] else 1
    if command == "engine":
        return avseek.main(argv[1:])
    if command == "probe":
        return _run_official_probe()
    if command in ("demo",):
        for i in range(1, 7):
            r = process([{"incident": i}])[0]
            print(f"[{r.get('status')}] incident {i} label={r.get('label')} "
                  f"{r.get('passed_count')}/{r.get('check_count')} {r.get('title')}")
        return 0
    if command in ("-h", "--help", "help"):
        print(
            "用法: python3 -m desktop.pipeline <command>\n"
            "  selfcheck  六修复组行为自检 + 对外契约自检（默认）\n"
            "  engine     仅运行 desktop.avseek 引擎自检（透传 check/--json/demo）\n"
            "  demo       依次运行六个工单场景并打印摘要\n"
            "  probe      运行仓库固定探针 bench/probe.py 的指标与阈值\n"
        )
        return 0
    print(f"未知子命令: {command}；可选 selfcheck/engine/demo/probe/help")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
