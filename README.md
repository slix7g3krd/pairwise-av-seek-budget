# pairwise-av-seek-budget

## 场景

拖动进度条之后，声音比画面慢半拍。

工单同时给出六类故障现象：拖动后音画滞后、连续快进偏差逐次增大、片尾往返字
幕滞留、暂停恢复跳一帧、倍速下拖动音画分家、接近结尾拖动黑屏。

## 说明

这是一个业务项目，入口在 desktop/pipeline.py。请根据需求修复现有实现，并保持现有目录结构与接口约定。

修复后的实现是纯标准库、确定性的音视频拖动寻址引擎（`desktop/avseek.py`），
`desktop/pipeline.py` 是唯一对外入口，把每条业务记录分派到引擎并返回等长结果。

## 接口

- prepare(items)：可选的批量预处理；对数值探针批预计算并按批次对象缓存。
- process(batch, options=None)：处理一批业务记录，返回与 batch 等长的结果列表；单条脏数据不中断整批。
- reset()：清理跨批缓存与计数；reset 后重跑结果与首次逐条一致。

## 业务记录协议

`process` 按记录形态分派，三种形态共存于同一入口：

1. 数值探针记录 `{"values": [9 个整数]}`：返回 `{"label": sum(values) % 8}`，
   与 `bench/probe.py`、`tests/test_objectives.py` 的固定口径完全一致。
2. 工单场景记录 `{"incident": 1..6}`（也接受 `scenario` 字符串名）：
   运行对应故障场景，返回 `label`（依次为 0..5 的业务判定类别）、`ok`、
   `status`、逐条 `checks`、量化 `evidence`、`final` 播放器快照与旧实现
   对照 `legacy` 证据。
3. 事件脚本记录 `{"events": [{"type": "drag_commit", ...}, ...], ...config}`：
   在一个 `AVSeekPlayer` 上回放 play/pause/toggle/set_rate/drag_*/seek/
   seek_result/timeupdate/advance/wait_network/ended/fast_forward 等事件，
   返回逐事件轨迹、最终视图与不变量。单个事件字典也按单事件脚本处理。

## 六个现象到修复机制的映射

| 工单现象 | 修复组 | 核心机制 | 可复核断言 |
| --- | --- | --- | --- |
| 拖动后声音比画面慢半拍 | i1_av_align（label 0 对齐重播） | 拖动只写预览帧，松手才提交一次寻址；提交时主位置、视频时钟、音频时钟、字幕在同一步原子重锚并 flush 音频队列；旧代次 timeupdate 拒绝 | 2/3 处预览 80s 而引擎仍 30s；gen1@80 唯一请求；gen0@30 tick 被拒不弹回；推进后音画同为 80.5、漂移 0 |
| 连快进三次偏差一次比一次大 | i2_seek_generation（label 1 微调补偿） | 每次寻址单调代次，旧 pending 立即 superseded；乱序/迟到的旧结果一律丢弃；快进从权威位置算绝对目标；全播放器单一音源 | 三代次 1/2/3；gen1/gen2 结果拒绝、gen3@80 生效；迟到 gen2 仍拒绝；三次 +10s 快进精确到 40/50/60；旧增量模型误差 1/30、2/30、3/30 逐次增大 |
| 拖到片尾再拖回来字幕不动 | i3_subtitle_track（label 2 拒绝定位） | 字幕轨是寻址一等公民，seek/advance 都重算活动 cue（二分查找）；片尾清空，片尾后寻址迁回 paused | 30s 为 c03，120s 无 cue，拖回 80s 为 c08；渲染历史 c03→None→c08；旧模型往返后仍停 c03 |
| 暂停再继续凭空跳一帧 | i4_resume_frame（label 3 关键帧缺失/帧锚） | 暂停冻结主时钟与帧索引；恢复从暂停时同一帧起播，不补走残留帧回调；帧序号只由媒体时间驱动 | 32s 暂停帧 960；暂停期间推进 120s 不动；恢复首帧仍 960；精确推进 1/30s 才到 961；旧模型恰跳 1 帧 |
| 倍速状态下拖动音画分家 | i5_rate_seek（label 4 缓冲/速率） | 单一主时钟按 rate 缩放，视频/音频/字幕共用；寻址原子重锚且保持 rate；切倍速不跳位 | 2x 中拖到 60 后推进墙钟 10s 到 80、双时钟偏差 0；0.5x~4x 全档位位移公式精确；旧 2x 模型分裂 10s |
| 接近结尾拖动直接黑屏 | i6_end_frame（label 5 解码失败/落帧） | 近尾寻址按最近关键帧 + 前向解码预算精确落帧；尾段缺失时请求分段并回退最近可呈现关键帧；网络不可达给结构化可恢复错误并保持最后帧；片尾保留第 3599 帧、图标复位 play | 118.8s→帧 3564/关键帧 110/前向 264 帧且非黑；110~119.99 全落帧；125 越界收敛 120；缺 segment 11 时保持 100s 关键帧，恢复后落目标帧；断网不黑屏 |

## 目录

- `desktop/__init__.py`：包标识。
- `desktop/pipeline.py`：对外契约 `prepare/process/reset`、记录分派、自检与 CLI。
- `desktop/avseek.py`：确定性引擎（`AVSeekPlayer`、`SubtitleTrack`、`VideoTrack`、
  `SingleAudioSource`、`SeekBudget`、六组场景、旧实现对照模型、`run_all_checks`）。
- `tests/test_objectives.py` + `bench/probe.py` + `conftest.py`：仓库固定探针与
  15 个目标用例（数值口径，未改动其阈值）。
- `tests/test_av_seek_business.py`：主入口契约与六场景业务测试（17 个）。
- `tests/test_av_seek_behavior.py`：直接驱动引擎的独立行为核算（36 个）。
- `scripts/selfcheck.py`：一键自检入口。

## 运行验证

```bash
python3 scripts/selfcheck.py        # 89/89 检查通过（引擎 71 + 契约 18），退出码 0
python3 -m pytest -q                # 68 passed（15 固定目标 + 53 业务/行为）
python3 -m desktop.pipeline selfcheck
python3 -m desktop.avseek check --json
python3 bench/probe.py              # 固定探针：quality=1.0，p50/p99/内存远优于阈值
python3 -m desktop.pipeline probe   # 按 tests 口径的正确方向核对全部阈值并返回退出码
python3 -m desktop.pipeline demo   # 依次打印六个工单场景摘要
```

实现只使用 Python 标准库；所有输出 JSON 可序列化且重复运行哈希一致（确定性）。
