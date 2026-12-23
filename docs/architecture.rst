QuLab 核心模块重构提案
======================

本文是架构提案。现有调用方式见 :doc:`cli/index`、:doc:`experiment/index`、
:doc:`experiment/storage` 和 :doc:`device/index`。下文区分已落地改动和目标路径。

决策摘要
--------

保留一条执行路径。用户通过 ``Lab`` 准备和提交实验，``Experiment`` 描述一次测量，
``ExecutionPlan`` 固定参数与版本，``Run`` 记录一次执行，``Dataset`` 保存测量数据。
一次扫描仍是一次实验。根据上轮结果再决定下一轮的逻辑属于工作流。

默认在本进程准备计划、编译指令、运行工作流和写本地存储。设备可以本地执行，也可由设备机上的
``DeviceServer`` 独占。数据服务按需独立启动。单机使用不要求启动任何服务。

最先处理导入依赖和执行所有权。存储格式、指令传输协议和目录改名分别提交，
从而可以独立验证和回退。

QuLab 3.0 的接口变更
--------------------

* ``experiment`` 负责实验计划、逐点执行、任务排队和运行查询。固定网格扫描使用
  ``Experiment`` 的轴和参数绑定，详见 :doc:`experiment/index`。
* ``device`` 负责设备声明、批次执行、远程连接和缓存。设备服务可单独安装 ``qulab-device``。
  主控端安装 ``QuLab`` 时会自动安装匹配的设备运行时。
  NS、虚拟设备和 VISA 驱动属于 autolab 的 ``autolab-drivers``。加载规则见 :doc:`device/index`。
* ``storage`` 管理数据集、文档、附件和归档。远程客户端和服务端共用内部模块
  ``storage._zmq``。存储升级仍可调用 ``experiment._upgrade``。
* 根包和命令按需加载。``qulab.executor``、``qulab.scan``、``qulab.sys``
  及其命令已移除，未保留隐藏入口或顶层别名。设备基准只在测试中保留旧数组编码的对照。
* 依赖 ``Scan``、``get_record``、``lookup`` 的外部脚本需要调整。
  新的任务和运行查询见 :doc:`cli/index`。旧扫描数据库不在新查询接口的读取范围内。
* ``Lab`` 已改为按管理器身份共享有界 FIFO。设备端整轮独占覆盖本地和远程调用。
  ``TaskWorker`` 为 Agent 提供持久队列，运行进度与尝试共用归档事务，详见 :doc:`experiment/tasks`。

目标结构
--------

.. code-block:: text

   qulab/
     config/                 ConfigSnapshot, ConfigStore, revision
     experiment/
       model.py              Experiment, Axis, Column, Output
       plan.py               ExecutionPlan, Point, PreparedStep
       lab.py                Lab, RunHandle
       replay.py             确定性历史核对
       _runner.py            本地 FIFO、取消和逐点执行
       tasks.py              任务入队、状态和资源查询
       worker.py             托管队列、计划核对和中断恢复
       backends/             Backend, Simulator, DeviceBackend
       archive.py            Archive, Run
       data.py               RunData, FieldView
       exchange.py           实验包语义、导入导出
     device/
       driver.py             Driver, Quantity
       manager.py            Access, DeviceManager, Reply
       loader.py             create_device
       _cache.py             已确认写入和波形复用
       remote.py             DeviceServer, RemoteDevices
       _wire.py              QLD1 控制帧和数值缓冲区
       service.py, cli.py    前台服务、配置检查和只读查询
     storage/
       local.py              LocalStorage
       dataset.py            Dataset, Array
       document.py           Document, Attachment
       _journal/             Run 日志、事务、索引和版本升级
       _blocks.py            数值块编码
       maintenance/          校验、迁移、备份、恢复
       remote/               RemoteStorage, StorageServer
     workflow/
       session.py            串联多次 Run 与工作流请求键
       optimize.py           ask/tell 策略和迭代历史
       calibration.py        依赖、有效期、复查、诊断和参数建议
     cli/                    命令装配和可选依赖

目录展示职责归属。第一阶段只建立稳定的公开导入路径，内部文件可以分批移动。
``config`` 管实验配置，``cli.config`` 管工具的路径和启动选项。
``fit``、``visualization``、``trace`` 和 ``monitor`` 仍可独立使用。

.. code-block:: text

   workflow ────────► experiment ──────► config
       │                  │
       │                  ├── Archive ─────────► storage
       │                  └── DeviceBackend ───► device
       └── 校准报告 ───────────────────────────► storage.Document

   CLI 和用户程序负责装配。storage、device、config 三者互不导入。

``experiment.model`` 和 ``experiment.plan`` 只依赖配置和数值类型。只有设备适配器依赖设备包。
``device`` 使用已解析的 qlispc 指令，设备服务不接收实验脚本、配置仓库或分析函数。
``workflow`` 依赖实验的公共接口。把现有 ``Lab.resume`` 的确定性重放提取成实验层的纯函数，
兼容方法与工作流都调用它，避免 ``experiment`` 反向导入 ``workflow``。

核心对象与接口
--------------

下面是调用契约草案。保留现有 ``prepare / run / submit / resume`` 的调用形式。
新增的持久化和队列接口只在包内使用，等第二种实现确实需要时再公开。

.. code-block:: text

   ConfigStore.snapshot()                             -> ConfigSnapshot
   ConfigStore.commit(patch, expected_revision=...)    -> ConfigSnapshot
   Lab.prepare(request, snapshot=...)                  -> ExecutionPlan
   Lab.submit(plan, machine=..., sample=...)           -> RunHandle
   RunHandle.progress() / cancel() / wait()           -> 状态 / 请求取消 / Run
   Backend.check(experiment)                          -> None
   Backend.execute(step, key=AttemptKey(...))          -> StepResult
   DeviceManager.execute(commands, request_id=...)     -> Reply
   RemoteDevices.execute(commands, request_id=...)     -> Reply
   Archive.open(run_id, allow_partial=...)             -> Run
   Run.data.read(name, sel=..., isel=...)              -> FieldView

用户代码只依赖公开路径，包内文件可以独立调整。

.. code-block:: python

   from qulab.experiment import Archive, Axis, ConfigStore, DeviceBackend, Experiment, Lab, mean
   from qulab.device import DeviceManager, DeviceServer, RemoteDevices
   from autolab_drivers.ns import MCI, NSBackend, QSync, VirtualNSBackend
   from autolab_drivers.virtual import virtual_manager
   from qulab.storage import LocalStorage

配置与计划
~~~~~~~~~~

``ConfigStore`` 当前是进程内实现。保留默认内存模式。需要多人共享时增加持久化实现，
按机台和配置作用域保存版本，使用同一个 ``expected_revision`` 冲突检查。
一次计划冻结参数、配置内容、目标、后端版本和程序版本。预览不接触硬件。
编译器按当前点的快照产生指令，版本或配置变化必须显式重建计划。
上层分析只产生配置变更建议，应用时记下来源 Run 和预期版本，重放不会再次写回。

固定扫描沿用 ``Axis`` 的笛卡尔积和 ``Column`` 的按轴绑定。同一轴绑定多列表示配对扫描。
跳点须保留原逻辑位置与状态，不能压缩掉坐标。``coords`` 描述单点结果内部的维度。
扫描点按需生成，避免把全量波形装入计划。对依赖前一次结果的扫描，工作流根据已保存结果提出下一批点，
每批形成一份可预览、可复核的计划。

运行与资源所有权
~~~~~~~~~~~~~~~~

一个计划可以执行多次。``plan_id`` 用于内容核对，``run_id`` 标识实际执行。
``(workflow_id, request_key)`` 为逻辑请求去重。相同请求返回原 Run，
计划内容或显式指定的机台、样品冲突时拒绝。尝试身份为 ``(run_id, step_id, attempt)``。

1. 提交前校验计划并持久化认领。进入有界 FIFO，由同一资源组共享的单个执行器处理。
   本地资源组默认是一套设备管理器，物理机台显示名和样品名不作锁键。
   队列满时明确拒绝，已认领的请求须留下可查询的终态。取消等待中的请求不写设备。
2. 取得整轮设备使用权后再次检查配置和目标。处理首个点之前才构造指令。
   运行中的取消在点与点之间生效。等待中的请求只占用队列项，不单独创建线程。
3. 每个点先写入尝试意图，再下发批次。只有确认尚未执行的 ``Rejected`` 可按设置重试。
   驱动异常、超时、丢失确认和不确定尝试必须停下。``resume`` 只重放可核验的完整历史，
   不会因为进程重启重发上一次的触发。
4. 所有字段和证据作为一次提交发布。采集成功而归档失败时分别记录执行与存储状态，
   允许校验后重新发布同一份结果，不自动重新采集。终态落盘后释放使用权。

**跨连接独占已实现。** 设备端将运行 ID 和会话的独立处理线程绑定，
覆盖整个多点执行。其他会话发来的写入和触发直接拒绝，
包括旧协议和本地调用。等待设备回应时不占用存储事务。断线要等当前批次退出，
丢弃缓存，对未确认的硬件状态先做恢复检查。单凭超时不能认定设备已空闲。
``DeviceGroup`` 可以将多台设备服务组合为一个资源组。主控跨机并行预检、分阶段下发和读回，
各机箱服务分别维护独占。跨组冲突由各设备服务拒绝。

设备与数据传输
~~~~~~~~~~~~~~

autolab 的驱动统一使用 ``Driver`` 和 ``Quantity``。命名和数字通道共用地址表，批次预检、
访问限制、动作和增量写入使用同一套声明。外部同步驱动可通过显式 ``Access`` 登记。
``NSBackend`` 负责机箱 I/O，
``DeviceBackend`` 负责执行一个实验点。``create_device`` 按登记目录和已安装的入口点查找驱动。
工厂调用和直接导入共用模块，避免重复定义类。旧设备包路径已删除。

* 连接内复用波形，机箱侧决定是否跳过独立的状态写入。保持只读快照和精确内容核对。
  数据相同也要逐条执行 StartCapture、TRIG、提交波形和复位。共享寄存器禁止按通道各自去重。
* 程序构建、编译和物理地址映射在调用侧完成，依赖具体机台的逻辑通过程序注册注入。
  一般波形由调用侧采样，NS 多音参数也可由设备端按槽位并行采样。
  同一采集的多个输出复用一次读取。需要原始 shot 时保留完整缓冲区。
* 设备端沿用 QLD1 的控制帧和独立数值缓冲区。存储远程接口当前仍有 Python 对象序列化。
  其升级单列版本，先覆盖按字段分片读取。复用数组编解码前先验证字节序、布局和复制次数，
  设备动作协议与存储查询保持各自的权限、配额和错误语义。

归档与存储
~~~~~~~~~~

目前 ``Archive`` 和原生数据集已共享 ``storage.db`` 及数值块。剩余问题在于归档层直接编写 SQL，
存储校验器了解实验表，且旧日志迁移反向导入实验包。建议保留同一底层存储，
分离实验语义和持久化实现。

.. list-table::
   :header-rows: 1
   :widths: 29 71

   * - 公开对象
     - 负责内容
   * - ``Archive`` 和 ``Run``
     - 计划还原、运行检索、执行与归档状态、逐点配置、尝试证据和实验包导入导出。
   * - ``Run.data`` → ``RunData``
     - 将现有 ``experiment.Dataset`` 改名。提供具名坐标、sel/isel、掩码、有效贡献数和懒读取。
   * - ``Run.dataset`` → ``storage.Dataset``
     - 维持本库原生数据集接口，用 ``owner_run`` 关联 Run。机台与样品分别保存在 ``machine`` 和 ``sample``。
   * - ``storage.Document``
     - 保存分析结论、校准报告和附件引用。报告链接输入 Run ID，避免另存测量数组。

由 ``storage._journal`` 内部统一实现 ``claim / begin_attempt / publish / fail / finish / history / read_fields``。
实验层传入计划描述、尝试键、数值样本和证据。存储层负责一次事务中发布块索引、字段引用和尝试状态。
相同结果的重复提交可接受，内容冲突必须报错。故障后读者只能看见已提交的范围。
先让现有 ``Archive`` 委托这些操作，再移动表定义、校验和升级代码。旧计划的领域转换留在显式迁移适配器，
由 CLI 装配。无需重写现有数据块，也无需迁移用户数据来验证代码重组。

扫描和校准能力取舍
------------------

.. list-table::
   :header-rows: 1
   :widths: 29 42 29

   * - 旧能力
     - 目标
     - 验收重点
   * - ``search/set/add_filter``
     - 规则网格用 Axis、Column、绑定和显式选择。动态依赖放在程序构建或工作流层。
     - 坐标、点顺序、联动变量和跳点一致。
   * - ``mount/promise/minimize``
     - 纯计算和设备动作分离。优化器保存版本、随机种子、每轮候选和观测，按 ask/tell 恢复。
     - 暂停恢复后候选序列一致，已执行点不重复触发。
   * - ``get_record/lookup``
     - 新数据用 Archive 查询、RunData 读取。
     - 旧记录号不能直接作为 Run 或 Dataset ID。
   * - ``maintain/diagnose``
     - 工作流编排检查、校准、分析和诊断。有效性依赖脚本版本、超时、依赖更新和报告判定。
     - 覆盖依赖失效、坏数据、人工确认及仅分析不写回。
   * - ``Registry/VAR/manual_analysis``
     - 移除旧入口。新代码使用配置快照、显式输入和按需设计的审阅流程。
     - 配置版本冲突会拒绝提交，重放不重复写回。
   * - ``executor.storage.Report``
     - 文档存报告，按工作流维护当前有效版本和参数变更来源。
     - 新报告可追溯到来源 Run，无需导入旧报告文件。

示例路径
~~~~~~~~

以粗扫后精扫为例。工作流生成第一份带请求键的 S21 请求，``Lab.prepare`` 冻结配置并给出扫描点。
``Lab.run`` 返回第一轮 Run。策略只读取 ``run.data`` 中需要的字段和通道，用结果决定第二份请求。
恢复时先核对第一轮计划并读回结果。最终报告记录两个 Run ID 和配置变更建议。
用户可单独读取任一轮原始数据，也可只重新运行分析。整个过程只有一套点执行器和一套数据写入逻辑。

实施进度
--------

**P0 清理旧模块和入口，已完成。** 独立解释器测试检查根包、存储和 CLI 的导入链。
退役测试覆盖包发现、根包导出和命令直接调用。存储服务通过 ``qulab storage server``
管理，Notebook 记录使用 ``qulab.trace``。此次清理未修改存储格式和设备指令协议。

**P1 收敛设备与执行权。** ``qulab-device`` 提供通用执行器和驱动加载接口。
具体设备实现与厂商后端由 autolab 分别交付。
``Lab`` 与机台托管进程共用逐点执行逻辑。虚拟 NS 回归已覆盖跨 Lab 与跨连接独占、
排队取消和断线核查。两轮相同波形只有一次 DMA，仍有两次布防、触发与读取。
多机箱同步和触发策略由 autolab 的 ``NSCluster`` 提供。

**P2 封装存储接口。** 逐项迁移 SQL，保留 ``Archive`` 的调用形式。
先做双路径只读对照，写入始终只有一个权威实现。用故障注入验证原子发布，
比较新旧读出的 dtype、形状、字节序、坐标、掩码和有效数。回归检索、批量交换、附件、迁移和增量备份恢复。

**P3 验证多轮实验。** 用 S21、T1Probe 和一个自适应优化例验证多轮执行、
断点恢复和结果追溯。自动校准能力按实际需求增补。

暂缓独立的调度服务、通用 RPC 平台和分布式存储。若出现多进程共同排队、跨机箱资源抢占或
本地存储吞吐无法达标，再用对应的排队时间、冲突次数和写入带宽决定是否拆服务。
