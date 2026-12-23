NS 机箱与离线虚拟设备
======================

本页示例需要 autolab 的 ``autolab-drivers`` 包。机箱部署示例和 systemd 模板见
``instruments/NS/qulab-device/``。启动方式见 :doc:`index`。

``MCI`` 负责 NS 业务板，``QSync`` 负责同步和触发，同一机箱的驱动共享一个后端。
``VirtualNSBackend`` 在内存中执行板卡操作。``NSBackend`` 在机箱侧打开设备时按需导入
``mci_core``。两个后端共用相同的通道声明、波形量化、解调矩阵生成和指令顺序。

单设备回环
----------

以下示例不加载原生库，也不连接网络。``Virtual`` 把一块 RD 和一个虚拟时钟组合起来，
``CH1.TRIG`` 使用当前 Shot 值发出一次触发序列。

>>> import numpy as np
>>> from qlispc.commands import READ, TRIG, WRITE
>>> from qulab.device import DeviceManager, FrozenWaveform, create_device
>>> manager = DeviceManager("loopback")
>>> device = create_device("Virtual")
>>> manager.register("v", device)
>>> wave = FrozenWaveform(np.full(2048, 0.5, dtype=np.float32))
>>> batch = [
...     WRITE("v.CH1.Waveform", wave),
...     WRITE("v.CH1.Output", True),
...     WRITE("v.CH5.Shot", 16),
...     WRITE("v.CH5.FreqList", [0.0]),
...     TRIG("v.CH1.CommitWaveforms"),
...     WRITE("v.CH5.StartCapture", 1),
...     TRIG("v.CH1.TRIG"),
...     READ("v.CH5.IQ"),
... ]
>>> with manager:
...     first = manager.execute(batch)
...     second = manager.execute(batch)
>>> second.values["v.CH5.IQ"].shape
(16, 1)
>>> second.skipped_writes
('v.CH1.Waveform', 'v.CH1.Output')
>>> [name for _, name, _ in device.backend.events if name in ("dma", "StartCapture", "TRIG")]
['dma', 'StartCapture', 'TRIG', 'StartCapture', 'TRIG']

多板回环
--------

``virtual_manager()`` 提供 ``rd``、``xy``、``z`` 和 ``sync`` 四个设备，也能接入
``DeviceServer``、``RemoteDevices`` 和实验层 ``DeviceBackend``。以下代码复用上面的波形。

>>> from autolab_drivers.virtual import virtual_manager
>>> with virtual_manager() as rig:
...     sync = rig.execute([TRIG("sync.CH1.SystemSync")])
...     reply = rig.execute([
...         WRITE("rd.CH1.Waveform", wave),
...         WRITE("rd.CH1.Output", True),
...         WRITE("rd.CH5.Shot", 16),
...         WRITE("sync.CH1.Shot", 16),
...         WRITE("rd.CH5.Coefficient", {
...             "start": 0.0, "stop": 256e-9,
...             "wList": [{"Delta": 0.0, "phase": 0.0, "weight": "one()"}],
...         }),
...         TRIG("rd.CH1.CommitWaveforms"),
...         TRIG("rd.CH5.StartCapture"),
...         TRIG("sync.CH1.TRIG"),
...         READ("rd.CH5.IQ"),
...         READ("rd.CH5.TraceIQ"),
...     ])
>>> reply.values["rd.CH5.TraceIQ"].shape
(1, 1024)
>>> np.testing.assert_allclose(reply.values["rd.CH5.IQ"], 16383 / 32767, rtol=1e-6)

虚拟 RD 按相同序号把 O1 至 O4 回环到 I1 至 I4。它按 DAC 和 ADC 采样率及两侧延迟进行零阶保持采样，
用已量化样点计算归一化的复数 IQ。所有 shot 确定性重复。XY 与 Z 的输出可以独立检查，
没有模拟外部连线、模拟电路带宽、噪声、时钟抖动、固件时序或 PCIe 速度。``backend.events``
依次记录槽位、操作和端口，供离线测试核对。单次虚拟读回上限 256 MiB。

机箱内并行
----------

将同类写入集中在一个批次内。各物理槽位使用共享的有界线程池，
``workers`` 默认 4，允许 1–32。每槽按序执行，同槽相邻波形用一次
``write_dac`` 填多个端口。合批可跨同一后端下的设备别名。
``CH1.CommitWaveforms`` 按工作线程数分组，每组先提交各槽的 DAC 传输，再等待完成。
每次 ``CH1.StartCapture``
先等所有系数写入，再并行布防。全部完成才执行后续 QSYNC 触发。
连续读出可跨槽位并行，结果仍按请求顺序排列。触发与系统同步始终独立执行。

简单多音可直接下发参数，例如
``WRITE("rd.CH1.Waveform", {"samples": 2048, "tones": [[1e6, 0.2, 0.0]]})``。
每项依次为频率 Hz、幅度、相位 rad，按该板 DAC 速率从第零个样点开始求余弦之和。
最多 32 音，样点数不得超过板卡容量，量化前检查合成幅度。相同参数复用已确认状态，
无需重新采样。更一般的波形仍由主控采样成数组。

真实机箱的组装接口
------------------

在运行设备服务的 Linux 主机上安装对应的 NS ``mci_core``、配置和原生库。
``autolab_drivers.ns`` 依赖其公开的 ``DirectBoardDriver`` 和 ``DirectQSYNCDriver`` 接口。
代码参考 autolab 的 ``instruments/NS/backend`` 及 ``instruments/CY/usage.md``。
无需启动 Quark 服务。以下工厂仅声明设备，实际槽位、板型和初始化参数由机台提供。

.. code-block:: python

   from qulab.device import DeviceManager
   from autolab_drivers.ns import NSBackend, MCI, QSync

   def make_chassis(name, boards, clock_slots, clock_parameters):
       backend = NSBackend(timeout=10)
       manager = DeviceManager(name)
       for alias, slots, kind, parameters in boards:
           manager.register(alias, MCI(backend, slots, kind, parameters=parameters))
       manager.register("sync", QSync(backend, clock_slots, parameters=clock_parameters))
       return manager

* 每台机箱绑定一个管理器。打开前核对机台的板型、槽位、参考时钟、采样率和输出条件。
  ``open()`` 会初始化实体板卡。后端先核验槽位和固件系列，打开后再次确认。
  ``SystemSync`` 是显式动作，要求完整槽位列表。按指定顺序执行停钟、配置 RF 时钟、同步产生、
  跟随模式、打开 SYSREF、QCCS 初始化与复位、关闭 SYSREF。异常时仍尝试关闭 SYSREF。
  这里覆盖单机箱同步。多机箱使用下文的 ``NSCluster``。
* ``rd`` 对应 AA33，CH1–4 为输出，CH5–8 为输入，适配器默认 DAC 8 GS/s、ADC 4 GS/s。
  ``xy`` 对应 DD30，8 路 6 GS/s。``z`` 对应 CD30，8 路 2 GS/s。
  ``ce70`` 对应 CE70，4 路 2 GS/s。多槽位按给定顺序每槽占 8 个编号，
  例如第二块 RD 的第一个输入为 CH13。``READ("rd.Capabilities")`` 返回打开后的速率和板型容量。
* ``Waveform`` 接受一维实数数组，范围为 [-1, 1]，超长拒绝。发送端负责将表达式采样、
  拆分 I/Q 并明确给出延迟，驱动不解释任意字符串。写入只填 DMA，
  每个有波形的逻辑设备要在布防前执行一次 ``CH1.CommitWaveforms`` 或 ``CH1.BeginWaveformBatch``。
  提交动作每次执行，无变更时底层可省略 DMA。``Output`` 和 ``Delay`` 单独配置。
* 同一 RD 槽位共用 ``Shot`` 与 ``CaptureMode``。Shot 范围 16 至 1048576，按 16 对齐。
  ``Coefficient`` 使用秒、Hz 和弧度，支持 1–16 音。``weight`` 可用常数 ``one()`` 或已在共享窗口上采样的数组。
  矩阵按负频率指数生成，同板取最长窗口，向上对齐到 1024 点，最多 8192 点。
  也可直接通过 ``PointNumber``、``FreqList`` 或 ``DemodulationParam`` 配置。
  同一块板的共享点数应保持一致。``CaptureMode=0`` 返回一个原始段，``1`` 返回所有段。
  IQ 形状为 (shots, tones)，TraceIQ 为 (segments, points)。
* 对一块 RD 只需显式布防一次，即可读取多个输入。在输入通道发 ``StartCapture`` 只布防所属槽，
  在 CH1 发则布防该逻辑设备全部槽。每条显式布防都会执行，重复布防可能取消上一次采集。
  先提交所有波形，再布防，接着触发，最后读出。QSYNC 的 Shot 必须与 RD 一致。
  异常时检查硬件状态，不能自动重发触发。操作机箱前仍需按机台规范验证实际输出和时序。

多机箱共用一个主触发器
----------------------

主控与每台机箱安装匹配的 ``qulab-device`` 和 ``autolab-drivers``，最低版本 0.1.1。
主控另需 QuLab 与 qlispc。每台服务的 ``[chassis.clock]`` 指定
``role = "master"`` 或 ``role = "follower"``，并在 parameters 中明确给出
``RefClock`` 和 ``TrigFrom``。主机箱的 TrigFrom 为 0，从机箱为 1。
单机配置省略 role 即可。主控文件示例如下。

.. code-block:: toml

   name = "rack"
   master = "a"
   [clients]
   a = "a-client.toml"
   b = "b-client.toml"

客户端文件沿用单机的双向 TLS 配置。建立连接时核对唯一主机箱、机箱身份和角色，
拒绝混接虚拟和真实机箱。源代码与双机箱演示见 autolab 的
``instruments/NS/qulab-device/cluster/``。

.. code-block:: python

   from autolab_drivers.ns import NSCluster
   from qulab.experiment import DeviceBackend

   with NSCluster.from_config("cluster.toml") as rig:
       rig.synchronize()
       backend = DeviceBackend(rig, programs, version="rack-v1", reduce_shots=True)
       # 在此上下文中构建 Lab 并等本轮任务完成。

``synchronize()`` 先停止主触发、终止各 RD 的旧采集、应用现场时钟参数。
随后七个阶段依次为主机箱停钟、全部板卡配置 RF 时钟、主机箱产生同步、
全部板卡进入跟随模式、主机箱打开 SYSREF、全部板卡完成 QCCS 初始化与复位、
主机箱关闭 SYSREF。所有板卡阶段均跨机箱等待完成。重新连接或其他会话改变设备状态后
要重新显式同步。各机箱独立调用本地 SystemSync 无法建立这些全局顺序。

测量批次的地址加上机箱别名，如 ``b.rd.CH5.IQ``。显式写主时钟和每个采集槽位的
Shot，提交各设备波形，然后布防、触发、读回。每点限一列主触发脉冲，
主机箱可以使用 TRIG 或 GenerateTrig，从机箱不开放发触发动作。
触发前再次检查所有连接的独占状态和采集线程。硬件边沿通过现场时钟线分发。
虚拟机箱在主触发确认后模拟从机输入。只有本次已布防的槽位可读 IQ 或 TraceIQ。
``SYNC(seconds)`` 会让主控统一等待一次。状态不确定时先核对全部机箱，
不能假定丢失回包表示触发未执行。

离线验证
--------

.. code-block:: bash

   uv pip install --no-deps -e ../autolab/autolab_runtime/device_drivers
   uv run --no-sync python -m doctest docs/device/ns.rst
   uv run --no-sync python -m pytest tests/device tests/experiment ../autolab/autolab_runtime/device_drivers/tests

若测试环境中存在 ``mci_core``，``test_installed_core`` 会使用真实 Python 板卡驱动，
替换硬件传输和 DMA 分配。缺少该包时此用例跳过，虚拟机箱测试仍可运行。
