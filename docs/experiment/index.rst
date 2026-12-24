qulab.experiment 实验计划与执行
================================

.. toctree::
   :maxdepth: 1

   storage
   tasks

在 QuLab 项目根目录使用已同步的 uv 环境。示例只使用三路合成信号，运行时无需 Quark 服务、驱动或真实配置。

.. code-block:: bash

   uv run python -m qulab.experiment.demo --describe s21.v1
   uv run python -m qulab.experiment.demo .cache/experiment-p0 --export
   uv run python -m qulab.experiment.demo .cache/experiment-p0 --workflow pilot --export

第一条打印请求 Schema、支持的读出和结果维度。第二条创建新的 workflow，执行两轮 S21。
粗扫有 3 次重复、41 个频偏点，每点同时读取三个通道，每路 1024 个 shot。
Q2 最小值落在粗扫边界，示例策略只用 Q0 和 Q1 精扫 21 点。
合成数据的最终频率为 6.6985 GHz 和 6.823 GHz。
第三条执行五轮 T1Probe，每轮包含两种制备状态，依次保留 3、3、3、2、1 路。
筛选策略和模拟信号仅供接口验证。

使用 Python 分开预览、执行和恢复
--------------------------------

.. code-block:: python

   from qulab.experiment import Archive
   from qulab.experiment.demo import CENTERS, locate, synthetic_lab
   from uuid import uuid4

   root = ".cache/experiment-p0"
   lab = synthetic_lab(root)
   workflow = uuid4().hex
   qubits = tuple(CENTERS)
   coarse = lab.resume(workflow, locate, qubits)
   print(coarse.plan_id, coarse.experiment.shape)  # (3, 41)
   step = coarse.preview(pos=(0, 20))
   assert step.config.require("Q1.Measure.frequency") == 6.82e9
   first = lab.run(coarse, workflow_id=workflow)
   print(workflow, first.id, first.execution_status, first.archive_status)

   # 下面的代码可在另一个进程中运行，只需要目录、工作流 ID 和 Run ID。
   result = Archive(root).open(first.id)
   iq = result.data["iq_avg"]
   print(iq.dims, iq.values.shape)  # (repeat, df, readout), (3, 41, 3)
   q1 = iq.sel(readout="Q1").isel(repeat=0)
   print(q1.values, q1.valid, q1.n_valid)
   print(result.config_at(20).require("Q1.Measure.frequency"))
   print(result.evidence(20))

   lab = synthetic_lab(root)
   fine = lab.resume(workflow, locate, qubits)
   assert fine.request["qubits"] == ("Q0", "Q1")
   second = lab.run(fine, workflow_id=workflow)
   print(lab.resume(workflow, locate, qubits))

也可以在命令行加 ``--resume WORKFLOW_ID``，T1 例子同时传 ``--workflow pilot``。
该操作只重放已提交的结果，打印下一份计划或最终结论。
``resume`` 从头运行确定性的 generator，依次校验请求键和计划 ID，
遇到不完整的 Run、分支冲突或重复键会停止。工作流中不得隐式写配置、连接设备或读取变化的外部选择。
对同一工作流和键重复提交相同计划会得到原 Run 的状态快照。单独调用 ``run(plan)`` 每次都会新建 Run。

直接从 JSON 预览
----------------

把以下请求保存为 ``request.json``，执行
``uv run python -m qulab.experiment.demo .cache/experiment-p0 --preview request.json``。
Python 端的对应入口为 ``lab.prepare(parse_request(payload))``，
其中 ``parse_request`` 从 ``qulab.experiment.demo`` 导入。错误由 Pydantic 的
``ValidationError.errors()`` 提供，机台能力不足的情况由模拟器在 prepare 时拒绝。

.. code-block:: json

   {
     "kind": "s21.v1", "key": "coarse", "qubits": ["Q0", "Q1", "Q2"],
     "centers_hz": {"Q0": 6700000000, "Q1": 6820000000, "Q2": 6940000000},
     "offsets_hz": {"start": -10000000, "stop": 10000000, "points": 41},
     "repeats": 3, "shots": 1024
   }

写一个单独的实验
----------------

.. code-block:: python

   import numpy as np
   from qulab.experiment import (
       Archive, Axis, Column, ConfigStore, Experiment, Lab, Simulator, mean, record,
   )

   def sample(step):
       t = step.config.require("Q0.delay")
       return {"iq": np.arange(step.experiment.shots) + 1j * t}

   t = np.array([0., 2e-9, 4e-9, 6e-9])
   exp = Experiment(
       name="delay", program="sample.v1", shots=8,
       axes=(Axis("repeat", range(2)), Axis("delay", t, "s")),
       bindings={"Q0.delay": Column(("delay",), t, "s")},
       outputs={"iq": record("iq"), "iq_avg": mean("iq")},
   )
   config = ConfigStore({"Q0": {"delay": 0.}})
   lab = Lab(config, Simulator({"sample.v1": sample}, version="demo-1"),
             Archive(".cache/experiment-p0"))
   plan = lab.prepare(exp)
   assert plan.preview(pos=(1, 3)).config.require("Q0.delay") == 6e-9
   handle = lab.submit(plan)
   run = handle.wait()
   assert run.data["iq"].values.shape == (2, 4, 8)
   assert run.data["iq_avg"].values.shape == (2, 4)

- ``Experiment`` 声明轴、按维名绑定的列、固定参数和结果。最右维最快，零个扫描轴时执行一个点。
  采样轴 shot 位于扫描维和读出等点内维之间。record、mean、total 可共享一次原始采集。
- ``ConfigSnapshot`` 按照基线、固定 overrides、逐点 bindings 的顺序整值替换。主配置只由
  ``config.commit(patch, expected_revision=...)`` 显式改变。示例使用进程内配置，持久配置与校准发布见 :doc:`../config/index`。
- ``ExecutionPlan`` 只按需展开点。计划 ID 包括请求、展开后的表、配置、程序名和目标版本。
  更新模拟程序或分析逻辑时须主动更新版本，框架不会自动识别所有 Python 依赖变化。
- ``Backend.check`` 做静态能力校验。``execute(step, key=...)`` 交付带尝试身份的
  ``StepResult``。同一资源组中的 Lab 串行执行，``handle.cancel()`` 在尝试间生效。
  跨进程提交和取消见 :doc:`tasks`。
  只有明确保证未触发的 ``Rejected`` 能按 ``retries`` 重试。超时等异常保留为 unknown。
- ``Run`` 的执行与归档状态分别查询。默认只打开 completed 且 sealed 的 Run。
  对其余状态可使用 ``Archive(root).open(run_id, allow_partial=True)`` 和 ``run.attempts()`` 排查。
  ``config_at`` 提供入口计划配置，``evidence`` 只返回记录到的事实。
- ``Dataset`` 可通过 ``data.at(step_id)`` 单点读取，``data.read(name, sel=..., isel=...)`` 按需读取，
  ``data[name]`` 会装载整个字段。
  缺测和无效样本由掩码区分。聚合结果另存有效贡献数。检查有效性后再分析结果。

归档与边界
----------

``Archive`` 与 ``LocalStorage`` 共享 ``storage.db`` 和 ``datasets/``。每次 Run 都有对应的原生数据集。
执行前先登记尝试，
单点所有字段在同一事务内发布。中断后仍在 running 的 Run 需要人工核对，恢复流程不会重测。
本地日志用于检验执行语义，尚未针对大规模传输、并发机台或长期存档做性能验证。

``--export`` 额外生成 ``exports/<run_id>/manifest.json``、``manifest.sha256`` 和
``objects/``。演示使用完整网格，原始采样已聚合，配置覆盖标记为 partial。
通用的 ``run.export`` 还支持已封存的跳点、重试和中断历史。详见 :doc:`storage`。
若同级目录有 autolab 工作区，可用独立读取器核对第 20 点。

.. code-block:: bash

   node ../autolab/docs/experiment-format/v0.1/read.mjs .cache/experiment-p0/exports/RunID 20

使用 :doc:`设备管理与批量指令 <../device/index>` 中的 ``DeviceBackend`` 可将每个点
转换为一批本地或远程设备动作。程序构建器负责生成已解析硬件地址和具体数值的 qlispc 指令。
上述示例仍只使用模拟器，未接入实际机台、迁移旧 RID 或接管 Quark 调度。
实际部署前还需用单台机的适配器离线核对配置、波形、指令和输出含义。
