设备管理与批量指令
==================

一次采集对应一个指令批次。机台侧的 ``DeviceManager`` 持有驱动并执行批次。
同进程可直接调用它。跨进程或跨机时，机台运行 ``DeviceServer``，调用端持有
``RemoteDevices`` 长连接。程序构建、逻辑通道到硬件地址的映射和实验归档由调用端负责。
支持原生波形的机箱可以在板卡侧采样。
设备服务没有配置表、任务队列或存储写入权限接口。

独立运行设备服务
----------------

``qurpc`` 3.x 提供设备 API 和同名命令，主控也可通过 ``qulab.device`` 导入相同的类。
通用运行时在 Python 3.11 及以上仅需 NumPy、MessagePack 和 Click，3.10 另需 tomli。
主控安装 QuLab 后会同时安装通用运行时。NS 的主控和机箱均需 qurpc 3.1 以上及
``waveforms>=3.7,<4``。机箱上的 autolab-drivers 0.3 会安装所需依赖。
机箱接收已展开的批次，无需安装编译器或实验框架。驱动包通过
``qurpc.chassis`` 入口点提供工厂 ``factory(name, options, config_dir)``。
工厂只装配未打开的管理器，实际 I/O 留给 ``open()``。

在同一父目录下检出 qurpc 和 autolab，从该父目录可构建两个 wheel。
机箱只需安装对应 wheel 和依赖。生产部署材料在 autolab 的
``instruments/NS/qurpc/``。

.. code-block:: bash

   uv build --wheel qurpc
   uv build --wheel autolab/autolab_runtime/device_drivers

例如，安装这两个包后，把下面内容保存为 ``virtual.toml``。

.. code-block:: toml

   name = "bench"
   [server]
   host = "127.0.0.1"
   port = 7641
   [chassis]
   provider = "virtual"
   workers = 4

.. code-block:: bash

   qurpc check --config virtual.toml
   qurpc serve --config virtual.toml
   # 在另一个终端中执行
   qurpc status --config virtual.toml
   qurpc inspect --config virtual.toml

命令标准输出为 JSON。服务占用端口并成功打开全部设备后才输出 ``ready``，
收到 SIGTERM 或 SIGINT 后停止接收新会话，等待在途调用结束并逆序关闭。
完整 CLI 的对应前缀为 ``qulab device``，只读查询另见 :doc:`../cli/index`。
远程连接需配置双向 TLS。主控文件只需同名 ``name``、``[client]`` 的
``host``、``port`` 和 ``[client.tls]`` 的 ``cert``、``key``、``ca``。
服务端在 ``[server.tls]`` 配置自己的证书、私钥和 CA。路径相对于各自 TOML。
仅本机明文回环允许直接拿服务端文件查询。生产客户端无需安装具体驱动。

设备入口与驱动加载
------------------

Autolab 驱动统一继承 ``qurpc.Driver``，用 ``Quantity`` 声明可读量、可写量和动作。
选择虚拟设备时，先确定测试需要验证什么。

* ``FakeInstrument`` 用于测试通道、传输和归档。读 ``M1.Trace`` 或 ``M2.Trace`` 得到
  128 个 shot 的独立随机轨迹，长度分别由各通道的 ``Size`` 决定，默认 1024。
  默认种子为 0，每次打开从头生成。输出通道支持写入和读回，写入不会改变随机轨迹。
* ``Virtual`` 使用 NS 的 MCI 和 QSync 实现，适合验证波形、采集、触发和 IQ 解调。
  ``virtual_manager()`` 可组合多块虚拟板卡。用法见 :doc:`ns`。

.. code-block:: python

   from qurpc import create_device
   from autolab_drivers.virtual import FakeInstrument, virtual_manager

   with create_device("FakeInstrument", seed=42) as scope:
       assert isinstance(scope, FakeInstrument)
       assert scope.read("IDN") == "Fake Instrument"
       scope.write("M1.Size", 16)
       assert scope.read("M1.Trace").shape == (128, 16)

两个短名称也可写作 ``fake_instrument`` 和 ``virtual``。重复创建会得到独立实例。
``VisaDevice`` 通过相同的工厂或类构造，打开时才加载可选的 PyVISA。
已有驱动如何迁移见下文。

自定义驱动可通过 ``qurpc.loader.path`` 登记可信的本地驱动目录。
加载器按登记顺序查找同名 Python 文件，再查已安装的 ``qurpc.drivers`` 入口点。选中文件后优先调用其
``device`` 工厂，未定义工厂时调用 ``Device`` 类。加载或构造失败时原样抛出异常，
避免误用同名设备。驱动模块在进程内复用，更新代码后应重启设备进程。

整轮占用
--------

通过 ``DeviceBackend`` 运行时自动从第一条指令之前独占到最后一个点和终态落盘。低层调用者也可显式使用
``with manager.reserve(run_id):`` 或 ``with remote.reserve(run_id):``。
本地持有者绑定执行线程，远端持有者绑定连接的独立处理线程。知道运行 ID 不授予控制权。
直接批次、增量批次和缓存失效命令都检查持有者。旧服务缺少整轮独占能力时，
实验后端会在执行前拒绝运行。

``describe()`` 返回管理器的 ``resource_id``、当前 ``run_id`` 和 ``recovery_required``。
同一会话保留已确认的写入缓存，扫描收尾的清零也会更新该缓存。
丢失持有者时，服务端等当前批次退出后清除状态，
阻止新批次，直至设备侧完成恢复检查并调用 ``confirm_recovered(run_id)``。
调度、取消与设备端确认的配合见 :doc:`../experiment/tasks`。

扫描中的波形
------------

``Lab`` 和 ``TaskWorker`` 使用 ``DeviceBackend`` 时，每个实际执行的点都应列出该点需要的
全部波形。执行器从当前占用的设备中枚举所有可写的 ``*.Waveform`` 地址。
首点将未指定的通道补零，之后只给上个已确认点有波形、本点省略的通道补零。
跳过的点和预检被拒的尝试不改变记录。再次使用之前的波形时，设备会重新写入。
``run.evidence(step_id)["evidence"]["zeroed_waveforms"]`` 列出该点自动补零的完整地址，
包括机箱别名。已确认的零值仍可由设备端增量缓存跳过。

驱动应接受一个全零的单样点 ``float32`` 数组并清除整个波形区。
使用 ``CH1.CommitWaveforms`` 或 ``CH1.BeginWaveformBatch`` 的设备仍需为显式写入安排提交。
若一个设备的波形和提交指令一起消失，执行器会为补零追加一次提交，在布防和触发前完成。
程序应保留所有需要的布防和触发动作。

发出过批次的扫描在结束、取消和出错时都会尝试清空所有可写波形，包括程序没有使用的通道。
多机箱并行写零，等待全部完成后再并行提交。收尾不会布防或触发，也不改动输出开关、
偏置和延时。直接调用设备的 ``execute()`` 仍按原批次执行，调用方负责维护波形和收尾。

用模拟驱动测试
--------------

.. code-block:: python

   from qlispc.commands import READ, WRITE
   from qurpc import DeviceManager, DeviceServer, RemoteDevices
   from autolab_drivers.virtual import FakeInstrument

   manager = DeviceManager("bench")
   manager.register("scope", FakeInstrument())
   batch = [WRITE("scope.M1.Size", 1024), READ("scope.M1.Trace")]

   with manager:
       local = manager.execute(batch)
       print(local.values["scope.M1.Trace"].shape)  # (128, 1024)
       with DeviceServer(manager) as server:
           with RemoteDevices(*server.server_address, name="bench") as remote:
               print(remote.describe())
               reply = remote.execute(batch)
               print(reply.request_id, reply.elapsed_ns, remote.last_transfer)
               assert reply.values["scope.M1.Trace"].shape == (128, 1024)

上例有两次独立的模拟采集。每次 ``execute`` 都有物理副作用的可能。连接应跨点复用。
服务端默认绑定本机随机端口，``server.server_address`` 给出实际地址。直接调用
``execute`` 的程序负责保存返回值和执行标识。用实验后端可以自动记录。

接入实验执行和归档
------------------

.. code-block:: python

   from qlispc.commands import READ, WRITE
   from qulab.experiment import Archive, ConfigStore, DeviceBackend, Experiment, Lab, mean
   from qurpc import DeviceManager, DeviceServer, RemoteDevices
   from autolab_drivers.virtual import FakeInstrument
   from qulab.experiment import Axis

   def build(step):
       return [WRITE("scope.M1.Size", 1024), READ("scope.M1.Trace")]

   manager = DeviceManager("bench")
   manager.register("scope", FakeInstrument())
   experiment = Experiment(
       name="trace", program="capture", shots=128,
       coords=(Axis("time", range(1024)),),
       outputs={"avg": mean("scope.M1.Trace", "time")},
   )
   with manager, DeviceServer(manager) as server:
       with RemoteDevices(*server.server_address, name="bench") as remote:
           backend = DeviceBackend(remote, {"capture": build},
                                   version="v1", reduce_shots=True)
           lab = Lab(ConfigStore({}), backend, Archive(".cache/device-demo"))
           plan = lab.prepare(experiment)
           run = lab.run(plan, machine="bench", sample="synthetic")
           print(run.execution_status, run.evidence(0))
           print(run.data["avg"].values.shape)  # (1024,)

本地运行时可把 ``manager`` 直接传给 ``DeviceBackend``。
``build(step)`` 应为无副作用函数，可读取 ``step.config`` 和 ``step.point``。
只有提交后才逐点调用它。更改设备映射、程序、驱动或结果解释时应更新 ``version``。
目标版本包含管理器名称和聚合模式。归档的 ``machine`` 与 ``sample`` 仍需独立填写。

读出和聚合
~~~~~~~~~~

* 默认用 READ 的完整地址作为输出的 source。多个输出可以消费同一份采集数据。
  如果驱动返回 I、Q 二元组，可以传入 ``decode(step, values)`` 将结果映射成
  ``{source: ndarray 或 Field}``。解码在调用端进行，失败不会重新触发。
* ``reduce_shots=True`` 是可选优化。对只有 ``mean`` 或 ``total`` 消费的地址，
  驱动端按首维求和，回传和，调用端根据已核验的 shots 计算均值与贡献数。
  同一个地址同时有 ``record`` 或 ``value`` 时回传原始结果，再在调用端聚合。
  直接调用时也可以传入 ``sum_shots={"scope.M1.Trace": 128}`` 请求按首维求和。
* 设备端聚合要求完整、有限的普通数值 ndarray，首维必须等于声明的 shots。
  掩码、不等贡献数、分离的 I/Q 或特殊解包应保留原始读出并使用自定义解码。
  只保存聚合结果时，将不能恢复每个 shot。

驱动和指令约定
--------------

* 设备名是地址第一个点之前的部分。默认按 ``Quantity`` 声明开放操作。
  可用 ``Access(reads=(...), writes=(...))`` 收窄范围，传入 ``Access`` 时
  还需通过 ``triggers`` 显式选择允许的触发动作。
  其他同步驱动须实现 ``open()``、``close()``，并显式列出允许的
  ``read(key)``、``write(key, value)`` 和 ``trigger(key)`` 对应的键。
  对厂商的 ``getValue/setValue`` 驱动，请在机台适配器中明确转换参数和通道编号。
* ``WRITE("awg.ch1.wave", array)`` 传递已采样数组。支持原生波形的驱动也接受实值波形对象。
  ``TRIG("sync.fire")`` 只调用已登记的触发动作。触发寄存器的值及单位由驱动确定。
  ``SYNC()`` 使用同步调用的天然顺序，``SYNC(seconds)`` 加入主机等待。累计等待上限
  60 秒，不保证硬件定时。对异步下发的硬件，驱动须自行提供完成确认。
  当前不接受 PUSH、FREE、未解析的逻辑地址和任意远程方法名。
* 管理器先核对所有动作、地址、重复读取和等待时间，再按给定顺序执行，最多 4096 条。
  具体数值合法性仍由驱动检查。管理器用一个工作线程负责开关设备和调度批次。
  普通驱动按顺序执行。忙时来自其他连接的批次会在执行前拒绝，不排到前一个采集之后。
  隔离边界是单批次，多点实验需要由上层独占机台。已发出的写入或触发无法回滚。
* 驱动返回的数组默认会在下一次驱动调用前做快照。只有驱动明确交付独立、永远不会重写的
  数组时，才设置 ``Access(owned_reads=True)`` 省去这次复制。驱动不能修改或异步重用收到的
  输入缓冲区。写入者也应保持输入不变直至调用返回。驱动若需长期持有可变输入，应自行复制。

批内并行
--------

驱动可通过 ``batch_executor(operation, key)`` 指定共享后端。连续、同方向、
地址互异且共用同一后端的指令可合批。重复地址、方向切换、动作、失效操作和
``SYNC()`` 均切断合批。后端的 ``execute_batch(operation, items)`` 负责物理资源互斥，
返回前要等所有在途工作退出。读操作在缓冲区复用前调用 ``item.capture(raw)``，
按请求顺序返回结果。所有分组成功后才确认本组缓存，失败将清空已确认状态。
结构化增量值可用 ``Quantity.cache_key`` 给出无歧义的标量或短字节串快照。
在非 TLS 原生套接字上，多段数组可合并到向量 I/O。TLS 按原加密连接逐段收发。

声明式驱动
----------

新驱动继承 ``qurpc.Driver``。构造时给出 ``Quantity`` 声明，管理器据此生成地址和权限。
整数通道 ``channels=(1, 3)`` 展开为 ``CH1.<name>`` 和 ``CH3.<name>``，
命名通道 ``channels=("M1", "M2")`` 直接使用原名。省略通道时只生成设备级键。
展开后重名的地址会在构造时被拒绝。
``validate`` 是无硬件副作用的检查函数，值不合法时抛出 ``TypeError`` 或 ``ValueError``。
管理器在批次执行前检查这些值。与硬件当前状态、数组幅值等有关的检查仍可能在驱动执行时失败。

.. code-block:: python

   from qurpc import Driver, Quantity

   class Source(Driver):
       def __init__(self, transport):
           self.transport = transport
           super().__init__([
               Quantity("Gain", (1, 2), "dB", writable=True, incremental=True),
               Quantity("Fire", (1,), action=True, writable=True),
               Quantity("Status", readable=True),
           ])

       def connect(self):
           self.transport.open()

       def disconnect(self):
           self.transport.close()

       def write_value(self, name, channel, value):
           self.transport.write(channel, name, value)

       def read_value(self, name, channel):
           return self.transport.read(channel, name)

``connect``、``disconnect`` 和实际读写都在管理器的同一工作线程执行。
``disconnect`` 应能回收部分打开的资源。对于 CY 一类有选路状态的设备，选通道、传块和读回应在同一次驱动调用内完成。
``action=True`` 允许 TRIG，经 WRITE 下发的动作也要声明 ``writable=True``。
显式指定 ``Access`` 可收窄驱动声明，不能为动作添加增量权限。

从装饰器驱动迁移
~~~~~~~~~~~~~~~~

原 ``BaseDevice`` 和动作装饰器已移除。将 ``@get``、``@set`` 的地址合并到
同一个 ``Quantity``，分别声明 ``readable`` 和 ``writable``。用 ``read_value``、
``write_value`` 实现读写。只有可安全跳过的状态写入才声明 ``incremental=True``。
原 ``post`` 中无参数的触发使用 ``action=True``，有参数的动作同时设置
``writable=True``。不再自动缓存未声明的读值，驱动按需维护自身状态。

直接操作时用 ``with driver:`` 打开连接，在同一线程调用 ``read``、``write``、
``trigger``。交给管理器时由管理器负责整个生命周期。原
``drivers.fake_instrument.Device`` 改用 ``autolab_drivers.virtual.FakeInstrument``。

``autolab_drivers.visa.VisaDevice`` 现继承 ``Driver``。读取 ``idn``、``opc``、``errors``，
用秒读写 ``timeout``。通过 ``trigger("reset")`` 发送设备复位，管理器会使写入缓存失效。
设备子类可扩展 ``declarations()``，通过 ``yield from super().declarations()``
保留通用操作。可注入 ``resource_manager`` 做离线测试，关闭设备只关闭该仪器会话。

波形复用和增量下发
------------------

**能否复用网络数据** 和 **能否跳过硬件写入** 分别判断。默认不跳过任何物理写入。
只有可独立设置、写入相同值不会产生新动作的状态，才适合声明 ``incremental=True``。
普通驱动可以在注册时用以下策略。键名不含设备名前缀。

.. code-block:: python

   from qurpc import Access, FrozenWaveform

   access = Access(
       writes=("CH1.Waveform", "CH1.Gain", "CH1.StartCapture", "Mode"),
       triggers=("fire",),
       incremental=("CH1.Waveform", "CH1.Gain"),
       always=("CH1.StartCapture",),
       invalidates=("Mode",),
   )
   # manager.register("awg", driver, access=access)
   fixed = FrozenWaveform(samples)  # 在点循环外创建一次

* 长连接自动复用顶层 WRITE 的普通数值数组，默认范围为 4 KiB 到 64 MiB。
  可变数组按 dtype、形状、布局和内容匹配，指纹相同还要逐字节确认。
  固定样点用 ``FrozenWaveform`` 预先快照，命中同一对象时无需重新扫描。它也适用于小数组。
  qurpc 3.1 两端各自为每条连接保留最多 1024 份、64 MiB 的波形，按最近使用顺序淘汰。
  连接 3.0 服务时，发送端沿用 128 份的上限。
  未命中时波形随当前批次发送，无需额外往返。
* NS 支持 ``WRITE("rd.CH1.Waveform", pulse)`` 直接传递实值 ``Waveform`` 和 ``WaveVStack``。
  在主控上使用 ``from qurpc import WaveformBlock`` 和 ``fixed = WaveformBlock.capture(pulse)``
  可提前冻结固定脉冲，再用 ``fixed`` 代替 ``pulse``。复数波形需要先拆分 I/Q。
  原生二进制块和采样参数一起参与缓存匹配。时间分辨率须一致，实际采样率取板卡配置。
  机箱以 DMA 视图作为 ``sample`` 的 int16 输出，保留原生 SIMD 采样和量化。
  无界信号应明确给出有限的 ``stop``，滤波及非线性校正需要从零开始的窗口。
* 只有同一连接上一批相同位置、相同地址、相同标量的可增量写入可以用占位符传输。
  服务端先恢复所有命令，再预检并依序执行。硬件状态按最近一次成功写入判断。
  同一通道连续写 A、B、A 会保留中间变化。TRIG、READ、SYNC 和动作寄存器每次执行。
  ``StartCapture``、``Trigger``、``GenerateTrig``、``BeginWaveformBatch`` 等有额外保护。
  厂商自定义动作请显式声明。别名或跨通道共享寄存器不宜按地址独立去重。
* ``always`` 优先于 ``incremental``。``invalidates`` 用于会改变其他寄存器的操作。
  qurpc 3.1 管理器另有最多 1024 项、64 MiB 波形的状态缓存，驱动报错、关闭、切换控制连接或复位会使其失效。
  面板或其他控制器改过设备后调用 ``manager.invalidate()`` 或 ``remote.invalidate()``。
  下次执行时在工作线程同步清理驱动缓存。``execute(batch, force=True)`` 让整批全量写入。
  失败后不自动重放，连接重建后需要重新传输波形。
* ``reply.commands`` 为逻辑指令数，``skipped_writes`` 逐项列出未调用驱动的地址。
  ``waveform_hits`` 和 ``reused_writes`` 分别统计波形引用和标量占位符的次数。
  ``DeviceBackend`` 将这三项随每个成功点存入 ``run.evidence(step_id)``。
  驱动和固件内部可能另有合并行为，物理 DMA 次数应从设备侧核对。

手动管理波形
------------

.. code-block:: python

   # 这里的 remote 已连接到注册了 awg 且允许 ch1.wave 写入的服务。
   ref = remote.upload(samples)
   try:
       for gain in gains:
           reply = remote.execute([
               WRITE("awg.ch1.wave", ref),
               WRITE("awg.ch1.gain", gain),
           ])
   finally:
       remote.release(ref)

引用仅在当前会话有效。显式上传有独立的配额，硬件是否写入仍由该地址的策略决定。
会话关闭时所有引用失效。连接已断时不必另行释放。
每连接最多 128 份、合计 256 MiB，服务端最多接受 4 个并发连接。

多机箱执行
----------

主控以 ``DeviceGroup(name, peers)`` 管理多个未连接的 ``RemoteDevices``，
每个别名固定使用一条连接和一个通信线程。上下文并行连接所有机箱，
按服务实例身份拒绝重复物理资源。整组的 ``resource_id`` 由排序后的资源身份生成。
``reserve(run_id)`` 并行申请独占，部分申请失败时释放已经获得的资源。
不同组只要有一台机箱重叠，其服务端独占就会阻止并发执行。

时序策略留给驱动包。驱动将单点指令拆成有序的 ``Phase``，
每个阶段按别名保存本机地址。组内依次执行以下操作。

#. ``prepare`` 将每台机箱的全部指令、波形增量和阶段长度一次发给对应服务。
   各服务先预检全点，全部回复成功后才开始 I/O。每条连接只保留一个待执行点。
#. ``advance`` 用点 ID 和本机阶段编号放行，跨机箱并发等待。
   任何一台未完成，都不能进入下一阶段。每个编号只消费一次。
#. 带 ``fence=True`` 的阶段先并行复核所有会话占用和本机就绪回调，
   包括当前阶段没有写入的机箱。共享动作收到全部确认后才会下发。
#. 同一阶段的读回并发解码，保留机箱前缀，按原始指令顺序组装结果。
   ``sum_shots`` 仍在各机箱执行。

准备后出现不确定结果时，组停止放行，请求各服务执行本机清理并进入待恢复状态。
断开的会话由服务端在检测到断线后清理。主控不重播触发。最终就绪确认到物理边沿之间
仍可能发生故障，软件屏障无法提供硬件互锁或原子触发。NS 使用方法见 :doc:`ns`。

NS 和虚拟设备
-------------

.. toctree::
   :maxdepth: 1

   ns

跨机部署
--------

在机台端由本地代码创建和登记可信驱动。跨机直连需要预先配置双向 TLS，
示例中的证书文件由运维提供。设备只应开放给有权操作该机台的客户端。

.. code-block:: python

   import ssl

   tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
   tls.load_cert_chain("server.pem", "server.key")
   tls.load_verify_locations(cafile="client-ca.pem")
   tls.verify_mode = ssl.CERT_REQUIRED
   with manager, DeviceServer(manager, host="0.0.0.0", port=7641, tls=tls):
       input("Press Enter to stop the device service. ")

调用端使用与证书一致的主机名，并核对管理器名称。

.. code-block:: python

   import ssl

   tls = ssl.create_default_context(cafile="server-ca.pem")
   tls.load_cert_chain("client.pem", "client.key")
   with RemoteDevices("bench.example.org", 7641, name="bench", tls=tls,
                      timeout=15) as remote:
       print(remote.describe())

非 TLS 连接限本机回环 IP。服务端默认输入超时 120 秒，包括等待下一条指令的空闲时间。
长时间停顿前请释放缓存，重新连接后须重新上传。驱动本身须有硬件 I/O 超时。
客户端截止时间不能中止正在运行的硬件操作。

执行状态与恢复
--------------

``InvalidBatch`` 表示执行之前拒绝。设备后端将其映射为 ``Rejected``，
可由 Lab 在显式设置 retries 后重新尝试。驱动异常、返回值无法编码、确认丢失或错误的回应
属于 ``ExecutionUnknown``。发生传输异常会丢弃连接。应检查机台实际状态和
``run.attempts()``，不要重新发送不确定的批次。

Lab 继续使用尝试日志。设备请求 ID 为 ``run_id:step_id:attempt``，
成功后 ``run.evidence(step_id)`` 记录请求 ID、后端版本、动作数、设备侧耗时和聚合地址。
每个管理器只在内存中记住最近 4096 个已进入执行阶段的 ID，拒绝重复执行。
此机制没有跨进程重启的恰好一次保证。多个设备管理器之间也没有跨节点原子事务。

传输与性能验证
--------------

QLD1 使用 TCP 长连接。8 字节前缀包含魔数与控制区长度。控制区采用 MessagePack，
只携带请求标识、操作、数组描述表和带索引的参数树。没有 pickle、动态导入或可执行对象。
原始数值区紧随控制区。使用 ``memoryview`` 和同步 ``sendall`` 发送，
接收端验证描述及总长度后通过 ``recv_into`` 直接填充最终的 NumPy 缓冲区。

* 支持 bool、标准 8 到 64 位整数、float16/32/64、complex64/128，保留字节序及 C/F 布局。
  非连续切片整理一次。同一报文中重复引用同一 ndarray 只发送一次。接收结果默认只读。
  还支持字符串键的字典、列表、元组、数值标量、复数和少量字节数据。
* 控制区上限 1 MiB，至多 1024 个数组，每条消息的数组合计最多 256 MiB。
  大波形应使用 ndarray。避免把每个采样值变成一个 Python 数字。
  内核网络栈、TLS、借用缓冲区快照、实验不可变字段与磁盘归档仍可能产生复制。
* ``reply.elapsed_ns`` 统计驱动批次执行时间。``remote.last_transfer`` 记录最近一次
  传输的应用层字节数和往返耗时，不含建立连接和构造请求的时间。

.. code-block:: bash

   uv run python -m tests.device.benchmark --repeats 60
   uv run python -m pytest tests/device tests/experiment

内存编解码基准使用一维 complex64 数组。测试内的 ``legacy_codec`` 复现旧协议的
两层 MessagePack 编码，``framed_codec`` 包含一次模拟的接收填充复制。
TCP 回环计时强制全量发送 WRITE 并 READ
相同大小的数据，使用独立缓冲区所有权。另测 16 次小指令分发与批量发送、固定波形引用和就地求和。
单向重复写入分别记录全量写、可变数组命中、固定波形命中的时延和发送量。固定波形计时不含首次快照。
CPU 时间取进程时间，包含同一进程的客户端、服务端和工作线程。回环吞吐累计发送与接收两个方向。
实际机台还需要单独测量网络、TLS、厂商驱动和归档的延迟。
