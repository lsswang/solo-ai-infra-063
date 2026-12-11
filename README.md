# 井下定位逗号日志流式考勤与矿灯核查台

纯 Python（标准库，无第三方依赖）实现三件事：

1. **流式复杂逗号日志状态机**：按 RFC 4180 放宽模式解析含成对转义引号与
   行内折行的中文日志，任意字节切点（转义引号中间、`\r\n` 中间、UTF-8 汉字
   中间）都不出错，残行挂起、末行残缺截断，空包/单字节/短流均与整段一次
   解析严密一致。
2. **可断流续读、幂等的在井工时账本**：每收齐一行立即预览并累加工时；以
   “记录结束（含终止符）”为粒度的绝对字节检查点落盘续读；凭 `end_offset`
   水位去重，断流重读（哪怕基站从头重灌整段）也**绝不把下井工时算成双倍**。
3. **矿灯与自救器领退核查台**：读考勤汇总的各采区在井人数，查额定人数帽
   （可压低）、充电架检修锁；在井人数顶格立拒、压低帽/检修锁拦截、隔壁未
   检修且有空位的采区正常发灯；已签发凭条（含旧版）永远原貌留底。

## 目录

```
mine_attendance/
  csvstream.py   流式 CSV 状态机（字节级，检查点）
  schema.py      表头推断、事件与时间解析、记录构建
  models.py      LogRecord / Event / LampRack / Decision / Slip
  ledger.py      可续读、幂等在井工时账本
  pipeline.py    解析→预览→结算→检查点/快照落盘 管道
  lampdesk.py    矿灯/自救器核查台
tests/           全切分、续读不翻倍、核查台、38k 压测
benchmarks/stress_report.py   独立压测报告
```

## 快速开始

```python
from mine_attendance import AttendanceLedger, AttendancePipeline

ledger = AttendanceLedger()
pipe = AttendancePipeline(
    ledger,
    on_line=lambda rec: print(rec.index, rec.miner_id, rec.area, rec.event.value),
    cadence="per_batch",       # per_line / per_chunk / per_batch / none
    batch_size=1024,
    persist=lambda state: ...,  # 落盘：可只登记 state.checkpoint（WAL 式）
)
for chunk in stream_of_bytes:   # 任意切点
    pipe.feed(chunk)
pipe.finish()
print(ledger.summary())         # 各采区在井人数、工时、总览
```

## 断流续读（工时不翻倍）

```python
# 第一次连接：落盘检查点与账本快照（访问 state.ledger 触发快照物化）
def persist(state):
    save(state.checkpoint, state.ledger)

# 断流后：
snapshot = load()
ledger = resume_ledger(snapshot)
cp = ledger.settled_offset
pipe = AttendancePipeline(ledger, resume_checkpoint=cp, replay_from=cp)
pipe.feed(raw[cp:])          # 从检查点干净续读
```

基站若**没记偏移、从头重灌整段**：

```python
ledger = resume_ledger(snapshot)
pipe = replay_full_stream(ledger, raw, from_offset=0)
# 已结算记录按 end_offset 水位全部丢弃，stats.duplicates_dropped>0，
# 工时不翻倍；stats.bytes_reread 报告重读字节。
```

`PipelineStats` 与 `result()` 会给出 `first_preview_byte`（首个预览字节位）
和 `bytes_reread`（重读字节）。

## 核查台

```python
from mine_attendance import LampDesk, LampRack

desk = LampDesk(ledger, safety_caps={"甲采区": 30}, racks=[LampRack("RA", "甲采区", 5)])
desk.lock_rack_maintenance("RB")          # 挂检修锁
desk.set_effective_cap("甲采区", 2)        # 压低人数帽

d = desk.review_request("M1", "甲采区", "RA", issue=True)  # 发灯并签发凭条
assert d.code.value in {"approved", "area_full", ...}
desk.read_slip("OLD1")                    # 旧版 → legacy_unreadable，原貌不变
```

判定优先级：采区人数顶格 → 压低帽超出 → 灯架检修锁 → 灯架无灯 →
灯架采区不符 → 通过。判定只看申请采区与指定灯架，隔壁采区互不影响。

## 压测（38000 条含折行备注）

```
python -m benchmarks.stress_report
```

在本机（aarch64，单核）实测：

| 指标 | 实测 | 上限 |
|------|------|------|
| 逐字节耗时 | ~0.7 s | 7 s |
| 长块耗时 | ~0.15 s | 2 s |
| 流式内存峰值 | ~1 MiB | 46 MiB |
| 两种切法工时一致 | 是 | 是 |

## 测试

```
python -m pytest tests/ -q
```

覆盖：空包、单字节、每个单切点、随机多切点、逐字节、跨块转义引号与 CRLF
中间、汉字中间、残行挂起、末行截断；断流从检查点续读、从头整段重放、重叠
重放均不翻倍；核查台的顶格/压帽/检修锁/隔壁正常/旧凭条留底；38k 压测与
时限、内存。
