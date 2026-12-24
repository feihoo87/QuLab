QuLab 命令行与 Agent 接口
=========================

安装后使用 ``qulab``，在源码环境也可用 ``uv run qulab`` 或 ``uv run python -m qulab``。
人工操作从 ``qulab --help`` 开始。Agent 从 ``qulab schema`` 开始，按需获取具体参数，
无需解析帮助文本、表格或进度条。

发现操作
--------

.. code-block:: bash

   qulab schema
   qulab schema runs.list
   qulab schema runs.preview
   qulab call sim.describe --input '{"kind":"t1_probe.v1"}'
   qulab schema device.status

``schema`` 返回操作目录、作用范围和退出码。``schema NAME`` 返回 ``input_schema``
（JSON Schema）、``result_fields``（成功时的顶层字段名）、``summary`` 和 ``effect``。
先按 ``effect`` 选择允许的操作，再按输入模式构造请求。目录仅包含显式注册的操作。

.. list-table::
   :header-rows: 1
   :widths: 23 35 42

   * - effect
     - 操作
     - 对本机的影响
   * - ``none``
     - ``sim.describe``、``sim.plan``、``device.virtual``
     - 返回模拟模板、计划或虚拟设备声明。无需数据库或设备连接。
   * - ``read``
     - ``runs.list``、``runs.show``、``runs.step``、``runs.preview``、``storage.check``
     - 只读打开既有本地库。缺库时返回错误。
   * - ``read``
     - ``tasks.plans``、``tasks.resources``、``tasks.list``、``tasks.show``、``tasks.wait``
     - 只读查询已发布计划、占用和进度。等待超时不会取消。
   * - ``read``
     - ``device.check``、``device.status``、``device.inspect``
     - 验证设备服务配置，或读取运行中服务的状态和设备能力。
   * - ``read``
     - ``config.list``、``config.get``、``config.run``、``config.history``、``config.diff``
     - 查询配置版本、已归档参数或更改记录。
   * - ``write_config``
     - ``config.init``、``config.commit``、``config.publish``、``config.rollback``、``config.fork``、``config.merge``
     - 创建配置树或追加版本。冲突返回退出码 4。并发协议和图形编辑器见 :doc:`../config/index`。
   * - ``enqueue``
     - ``tasks.submit``
     - 异步提交模拟或已批准的机台任务。设备执行器可以据此触发采集。
   * - ``cancel``
     - ``tasks.cancel``
     - 持久化停止请求，保留已采集的数据。
   * - ``start_simulator``
     - ``tasks.start``
     - 按需启动处理本地模拟队列的进程。
   * - ``create_file``
     - ``runs.read``
     - 将指定字段的切片写入新 CSV 或 NPZ 文件。
   * - ``create_directory``
     - ``runs.export``
     - 将单次已封存运行写入新目录。完整包包含配置快照和尝试记录。
   * - ``write_archive``
     - ``sim.run``、``runs.import``
     - 可以创建或更新本地归档。导入接受 QuLab 原生单次运行包或集合。

``call`` 接受一个 JSON 对象。可用 ``--input '{"key":"value"}'`` 直接传入，
``--input @request.json`` 读取 UTF-8 文件，或 ``--input -`` 从管道读到 EOF。
省略时使用 ``{}``。不会等待终端确认，也不会根据当前目录自动选择归档或最近一次运行。
拒绝重复的 JSON 键、未知参数及不符合模式的类型。机器调用不接受驱动导入路径或脚本。

需要提交后退出、跟踪进度或取消任务时，参阅 :doc:`../experiment/tasks`。
以下示例演示等待模拟完成的同步调用。

一次完整的离线调用
------------------

下面的 Python 示例把参数作为标准输入发送，使用独立进程模拟 Agent 的每次调用。
示例会在当前目录下的 ``.cache/qulab-sim`` 创建一份模拟归档。
也可以通过 ``qulab schema sim.plan`` 的 ``input_schema.properties.request.examples``
获取一份可执行的请求。支持 ``t1_probe.v1`` 和 ``s21.v1``，用 ``sim.describe`` 查看各自的字段。

.. code-block:: python

   import json
   import subprocess
   import sys

   def call(name, **params):
       p = subprocess.run(
           [sys.executable, "-m", "qulab", "call", name, "--input", "-"],
           input=json.dumps(params), text=True, capture_output=True, timeout=30,
       )
       reply = json.loads(p.stdout)
       if reply["version"] != 1 or reply["operation"] != name:
           raise RuntimeError("Unexpected QuLab response")
       if p.returncode or not reply["ok"]:
           raise RuntimeError(reply["error"])
       return reply["data"]

   root = ".cache/qulab-sim"
   request = dict(kind="t1_probe.v1", key="pilot", qubits=["Q0", "Q1"],
                  shots=16, delay_s=1e-6)
   plan = call("sim.plan", request=request)
   run = call("sim.run", request=request, plan_id=plan["plan_id"],
              workflow_id="demo", root=root)
   if (run["execution"], run["storage"]) == ("completed", "sealed"):
       point = call("runs.preview", root=root, run_id=run["run_id"],
                    field="population", sel={"readout": "Q0"})
       print(point["coords"], point["values"], point["valid"])

``sim.plan`` 先检查请求并返回计划 ID、目标、点数和字段布局。CLI 单次模拟限制为
100000 个逻辑点和每点 1048576 个 shot。``sim.run`` 重新核对计划 ID。
在同一归档中，重复使用相同的 ``workflow_id`` 和 ``request.key`` 只返回原运行的状态。
同一键对应不同计划时返回冲突。若进程超时，先按原键查询，再决定是否继续。
原记录可能仍为 ``running``，重发相同请求不会重新执行未完成的点。

.. code-block:: bash

   qulab call runs.list --input '{"root":".cache/qulab-sim","workflow":"demo","key":"pilot"}'
   qulab runs list --root .cache/qulab-sim --workflow demo --key pilot
   qulab runs list --root .cache/qulab-sim --where '{"inputs.delay_s":{"stop":0.00001}}' --json

检索、证据与切片
----------------

查询条件取交集。``machine`` 是机台，``sample`` 是样品，``run_id`` 对应一次运行。
``where`` 支持 ``config.``、``request.``、``inputs.``、``overrides.`` 下的标量精确值
和含两端的数值区间。时间查询使用含时区的 ISO 时间，含 ``since``，不含 ``until``。
默认按开始时间从新到旧，每页 20 条，最多 100 条。将 ``next_offset`` 传给下一次查询的
``offset``，遇到 ``null`` 结束。新写入会改变页边界，持续采集时按运行 ID 去重。

将下例的 ``RUN_ID`` 替换为上一步返回的 ``items[].id``，或 ``sim.run`` 返回的 ``run_id``。

.. code-block:: bash

   qulab runs show --root .cache/qulab-sim --run-id RUN_ID --json
   qulab runs step --root .cache/qulab-sim --run-id RUN_ID --step 0 \
       --config-key Q0.Measure.frequency --json
   qulab runs preview --root .cache/qulab-sim --run-id RUN_ID --field population \
       --sel '{"readout":"Q0"}' --isel '{"prep":{"start":0,"stop":2}}' --json
   qulab runs read --root .cache/qulab-sim --run-id RUN_ID --field population \
       --sel '{"readout":"Q1"}' --out .cache/q1.npz
   qulab runs export --root .cache/qulab-sim --run-id RUN_ID --out .cache/bundle
   qulab runs import --root .cache/qulab-copy --source .cache/bundle

* ``runs.show`` 返回状态、尝试计数、计划摘要和字段形状，不解码样本。
  ``runs.step`` 使用从零开始的逻辑点号，返回该点的尝试和执行证据。
  可选的 ``config_key`` 读取成功尝试的入口配置。设备实际写入和读回值以执行证据为准。
* ``sel`` 按坐标选取，区间含两端。``isel`` 按位置选取，切片遵循 Python 规则。
  同一维度只能采用一种方式。支持列表，标量将固定该维度。读取未完成运行需显式给出
  ``partial=true`` 或 ``--partial``。
* ``runs.preview`` 在解码前检查所选结果最多 64 个元素。返回坐标、固定标签、单位、
  ``values``、有效性 ``valid`` 和实际贡献数 ``n_valid``。复数用 ``real`` 与 ``imag`` 表示，
  掩码位置和未知计数用 ``null``，非有限浮点数用字符串 ``nan``、``inf``、``-inf``。
* 较大的切片用 ``runs.read``，只返回路径、字节数、形状和类型等元数据。
  文件及导出目录均须使用新路径。数据格式和集合交换详见 :doc:`../experiment/storage`。

输出与恢复
----------

``schema`` 和 ``call`` 的标准输出为一行 JSON。``tasks``、``runs``、``sim``、``device`` 也可以加
``--json`` 获得同一格式。``--help`` 用于人工阅读。诊断信息走标准错误。

.. code-block:: json

   {"version":1,"operation":"runs.list","ok":true,"data":{"items":[],"next_offset":null},"error":null}

成功时退出码为 0。``ok`` 仅说明调用成功。实验结果需检查 ``execution`` 和 ``storage``，
完整性检查需查看 ``storage.check`` 的 ``healthy`` 和 ``report``。
失败时 ``data`` 为 ``null``，``error`` 包含 ``code``、``message`` 和 ``details``。
程序按 ``code`` 分支。校验错误可按 ``details[].loc`` 定位参数。

.. list-table::
   :header-rows: 1
   :widths: 12 22 66

   * - 退出码
     - code
     - 建议处理
   * - 2
     - ``invalid_input``
     - 对照 ``schema NAME`` 检查输入、切片和约束。
   * - 3
     - ``not_found``
     - 核对归档路径、运行 ID、字段或坐标。
   * - 4
     - ``conflict``
     - 检查已有输出、运行状态或计划 ID。保留原请求键排查。
   * - 5
     - ``io_error``
     - 检查目录权限和数据库状态。
   * - 1
     - ``internal_error``
     - 保留版本、操作名与可复现的输入。
   * - 130
     - ``interrupted``
     - 中断后先检查已有记录和输出。

终端界面的取舍
--------------

当前保留普通终端列表、逐点查询和现有图形监视器。``storage``、``trace``、``monitor``、
``plot`` 按需加载，沿用各自的参数和输出。旧执行器、注册表、扫描服务和 DHT 命令已删除。
用 ``qulab tasks`` 管理任务，用 ``qulab runs`` 查询运行，用 ``qulab storage server`` 管理存储服务。
机器入口不开放任意设备指令或数据删除。提交已发布计划可能引起真实设备动作。

现有任务队列、设备占用和运行进度已提供只读查询。若值守人员需要同时跟踪它们，
可增加独立的 ``qulab ui``。它应复用操作定义，
按需读取单点详情，退出界面只停止观察。普通命令和管道始终保持非交互调用方式。

设备服务
--------

.. code-block:: bash

   qulab device check --config chassis.toml --json
   qulab device serve --config chassis.toml
   # 另一个终端
   qulab call device.status --input '{"config":"client.toml"}'
   qulab call device.inspect --input '{"config":"client.toml"}'

``check`` 检查服务端配置和已安装的机箱插件，不打开设备。启动可能初始化真实板卡，
因此 ``serve`` 只提供给前台命令和进程管理器，未注册为 Agent 操作。
``device.status`` 返回服务身份、设备、运行占用和待恢复的运行 ID，
``device.inspect`` 的 ``manager`` 还列出拓扑、允许的动作和增量写入键。
查询建立独立连接，不申请占用。离线的 ``device.virtual`` 需要安装虚拟设备插件。
机箱独立命令和配置示例见 :doc:`../device/index`。
