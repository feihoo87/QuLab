qulab.calibration 观测与模型版本
================================

在已有的 LocalStorage 中保存标量观测、采信记录和模型候选。使用同一个
storage.db 和 SQLite 写事务。运行时配置的发布仍由 qulab.config 处理。
模块不解释物理单位、拟合算法或样品的可比条件。

写入与检索
----------

.. code-block:: python

   from datetime import datetime, timezone
   from qulab.calibration import CalibrationStore, Evidence, Observation

   journal = CalibrationStore("./demo")
   source = Evidence(run_id="archive:42", dataset_id="D4",
                     selection={"steps": [1, 2, 3], "channel": 0},
                     analysis="example", version="1")
   point = Observation(machine="bench", sample="S1", subject="A", quantity="gain",
                       unit="1", method="regression", source=source,
                       coordinates={"input": 3.0}, context={"profile": "nominal"},
                       observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                       value=0.98, statistical=0.02, systematic=0.01)
   key, = journal.append([point])
   journal.review(key, "accepted", expected_revision=0, author="alice", reason="checked")
   inputs = journal.query(machine="bench", sample="S1", subject="A", quantity="gain")
   model = journal.save_model("gain/A", {"gain": inputs[0].value}, [key],
                              expected_revision=0, author="alice")
   assert journal.model("gain/A", 1).evidence == (key,)

- 可直接传入 archive.storage。对已完成且封存的本地实验使用
  Evidence.from_run(run, selection=..., analysis=..., version=...)。
  它记录冻结配置来源。逐点覆盖、线路和执行证据仍需通过 Run 和选择器还原。
  旧档使用带命名空间的 run_id，校验值由导入者计算及核实。
- 同一原始输入由机台、样品、对象、物理量、Run、Dataset 与 selection 标识。
  selection 应包含完整输入范围并保持稳定。以 analysis 和 version 区分重新分析。
  同键同值重试不会重复写入，改变结果需新分析版本。部分重叠的不同选择器
  需要分析器自行识别相关性。
- query 的 since 包含起点，before 不包含终点，均按带时区的采集时间。
  status 默认为当前已采信，可传 None 查全部。返回对象保留初始 status。
  最新审核以 reviews(key) 为准。仅按采集时间过滤无法还原历史时点的审核状态。
- 模型 revision 从 1 开始。保存时在同一写事务检查版本及证据，只接受已采信、
  无重复输入的 ID。请求版本冲突应重读。versions() 列出各版摘要，
  affected(key) 查受影响的模型。撤销审核保留历史快照。
  跨进程只读查询使用 CalibrationStore(path, read_only=True)。
- payload、selection、context 和 quality 仅保存有限 JSON 值。大数组放在
  Dataset，模型以引用记录。将 storage.db 纳入存储备份，单个 Run 的导出
  不会附带跨 Run 的校准日志。
