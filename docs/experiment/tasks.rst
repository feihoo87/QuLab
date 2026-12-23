任务调度与设备占用
==================

一次提交对应一个 Run。任务 ID 就是 ``run_id``，用同一 ID 查询排队状态、取消、
读取数据和检查执行证据。``plan_id`` 标识冻结的输入，允许相同计划执行多次。
在同一个本地归档中，``workflow_id`` 与 ``key`` 共同标识一次逻辑请求。

从 Agent 提交
-------------

先运行 ``qulab schema tasks.submit`` 查看输入约束和操作影响。下面的脚本只使用内置模拟器，
每次调用都启动独立的 CLI 进程。可把脚本保存后用 ``uv run`` 运行。

.. code-block:: python

   import json
   import subprocess
   import sys

   def call(name, **params):
       proc = subprocess.run(
           [sys.executable, "-m", "qulab", "call", name, "--input", "-"],
           input=json.dumps(params), capture_output=True, text=True, timeout=30,
       )
       reply = json.loads(proc.stdout)
       if reply["version"] != 1 or reply["operation"] != name:
           raise RuntimeError("Unexpected QuLab response")
       if proc.returncode or not reply["ok"]:
           raise RuntimeError(reply["error"])
       return reply["data"]

   root = ".cache/tasks"
   request = dict(kind="t1_probe.v1", key="pilot", shots=16, qubits=["Q0"], delay_s=1e-6)
   plan = call("sim.plan", request=request)
   submission = call("tasks.submit", root=root, workflow_id="demo", request=request,
                     plan_id=plan["plan_id"])
   ref = dict(root=root, run_id=submission["task"]["run_id"])
   print(submission["created"], ref)
   task = call("tasks.wait", **ref, timeout=10)["task"]
   print(task["state"], task["done"], task["total"])
   if (task["execution"], task["storage"]) == ("completed", "sealed"):
       print(call("runs.preview", **ref, field="population")["values"])

内置 ``sim`` 队列在提交后按需启动独立的本地进程。启动请求会合并，队列排空后进程退出。
``defer=true`` 只阻止本次提交启动新进程。已在运行的执行器仍会取走任务。
``qulab tasks start --root .cache/tasks`` 可以唤醒暂缓启动或中断后的模拟队列。
命名设备队列由机台程序单独托管。

将 ``RUN_ID`` 替换成提交返回的 ID。命令都可以单独调用。

.. code-block:: bash

   qulab tasks list --root .cache/tasks --workflow-id demo --key pilot --json
   qulab tasks resources --root .cache/tasks --json
   qulab tasks show --root .cache/tasks --run-id RUN_ID --json
   qulab tasks cancel --root .cache/tasks --run-id RUN_ID --json
   qulab tasks wait --root .cache/tasks --run-id RUN_ID --timeout 10 --json
   qulab runs step --root .cache/tasks --run-id RUN_ID --step 0 --json

* ``tasks.submit`` 返回 ``created`` 和 ``task``。超时或丢失响应后按工作流及请求键查询，
  可以原样重发。相同请求返回同一个 ID。冲突或队列满返回 ``conflict``，退出码为 4。
  若需再做一次测量，显式使用新的键。机台和样品是来源信息，不能用它们绕开设备独占。
* ``tasks.list`` 返回 ``items`` 与 ``next_offset``，每页最多 100 条。按提交顺序逆序展示。
  ``position`` 是当前归档中该资源等待队列的位置，从 1 开始。排序不代表执行优先级。
* ``tasks.show``、``tasks.wait`` 和 ``tasks.cancel`` 都返回 ``task``。
  ``timeout`` 单位为秒，取值 0 至 3600，默认 30。等待超时仍返回最近状态，
  ``terminal=false`` 时可以继续等待。停止轮询不会取消任务。
* ``tasks.resources`` 返回各资源的当前 ``run_id``、执行进程 ``worker_pid``、
  等待数量 ``queued`` 和待核查的 ``recovery_required``。这是该归档的调度记录。
  设备端实时持有者可通过 ``manager.describe()`` 或 ``remote.describe()`` 查询。
  归档中没有当前任务不能证明其他客户端也未占用设备。

状态和取消
----------

``ok`` 说明 CLI 操作成功。``state`` 描述调度与运行状态，``terminal`` 表示任务已经结束。
``submitted`` 为入队时间，``acquired`` 为执行器取走任务的时间，``ended`` 为终态落盘时间。
``current_step`` 从零开始，``done`` 统计已发布和明确跳过的逻辑点，重试不重复计数。
要区分跳过、成功和失败的尝试，查询 ``runs.show`` 或 ``runs.step``。

.. list-table::
   :header-rows: 1
   :widths: 24 76

   * - state
     - 语义
   * - ``queued``
     - 已原子认领请求键和数据集，等待执行。取消后直接进入 ``canceled``，没有设备动作。
   * - ``running``
     - 执行器已取走任务。进入设备后端时取得整轮使用权，再次核对配置、目标和计划。
   * - ``cancel_requested``
     - 停止请求已持久化。当前已认领的尝试仍可完成和归档，不会开始下一次尝试。
   * - ``completed``、``canceled``
     - 已正常结束或在边界停止。最后一次尝试已经开始时，任务可能先正常完成。
   * - ``failed``、``unknown``
     - 已失败，或无法确定采集结果。查询 ``error`` 和尝试记录。未知执行不会自动重发。
   * - ``archive_failed``
     - 采集成功后发布失败。``execution=acquired`` 和 ``storage=failed`` 分开保留。

取消和认领下一个尝试在同一个 SQLite 写入顺序中裁决。触发、布防、等待设备回复与样本处理
期间不会强行杀进程。重复取消终态任务只返回原状态。部分数据可以用 ``runs.preview`` 或
``runs.read`` 加 ``--partial`` 显式读取。执行未知、取消或失败时仍要检查有效性掩码。

扫描通过 ``DeviceBackend`` 实际下发指令后，执行器在终态落盘和释放设备前清空全部可写波形。
仅排队、全部跳过或所有尝试均在预检时被拒的任务没有清零动作。
如果最后一次采集成功但清零无法确认，任务仍标为 ``unknown``。已归档的数据可以部分读取。
命名设备队列暂停放行，需核对任务和设备两侧的恢复状态。详见 :doc:`../device/index`。

机台程序如何托管
----------------

``Lab.submit`` 适合已有 Python 进程。每个设备管理器在进程内共享一个有界 FIFO，
可通过 ``Lab(..., queue_capacity=64)`` 设置等待上限。多个 Lab 及连接指向同一管理器时共享
调度通道，独立管理器可并发执行。运行中可调用 ``handle.progress()["task"]`` 和
``handle.cancel()``。本地 Python 回调保留在进程中，进程退出后不会尝试重建这些回调。

需要接受独立 Agent 请求时，机台程序创建已绑定配置、程序表和设备管理器的 Lab，
选择固定资源名，并显式发布允许提交的计划。下面用独立的模拟 Lab 演示机台程序一侧。

.. code-block:: python

   from threading import Event
   from qulab.experiment import TaskWorker
   from qulab.experiment.demo import T1Probe, synthetic_lab

   lab = synthetic_lab(".cache/supervised")
   worker = TaskWorker(lab, "bench")
   plan = lab.prepare(T1Probe(key="inspect", shots=16, qubits=("Q0",), delay_s=1e-6))
   print(worker.publish(plan), flush=True)
   stop = Event()
   worker.serve(stop)  # 服务进程可在另一个线程调用 stop.set()

在另一个终端从 ``tasks.plans`` 取得资源名、计划 ID 和绑定的请求键。
下面的 ``PLAN_ID`` 需要替换成实际值。若计划没有绑定键，请在提交时提供 ``--key``。

.. code-block:: bash

   qulab tasks plans --root .cache/supervised --resource bench --json
   qulab tasks submit --root .cache/supervised --resource bench \
       --plan-id PLAN_ID --workflow-id check-01 --key inspect --json

命名资源只接受已发布计划的 ID，不能附带脚本、驱动、地址、配置补丁或修改后的请求。
执行器进程还会核对自己本次启动以来批准的计划集合。重启后需要再次发布允许的计划。
``tasks.plans`` 是持久化的目录，不能代替进程存活检查。``worker.drain()`` 可用于一次性处理队列。
``worker.serve(stop)`` 适合由机台程序托管，停止时等待当前运行结束。

部署与恢复
----------

* 每项任务占用一个资源组。为同一套设备配置一个固定的命名队列和一个托管程序。
  队列默认允许 64 个等待任务。认领任务、工作流去重、取消、点进度和归档结果共用
  ``storage.db``。执行器只在短事务中更新状态。工作目录中的 ``.qulab-*.lock`` 文件
  用于本机进程互斥，文件存在并不代表仍有进程持锁。运行中不要删除这些文件。
* 托管执行器重新获得操作系统锁时，旧进程尚未结束的运行转为 ``unknown``，不会重新触发。
  模拟队列可以继续执行后面的任务。命名队列进入恢复等待，后续计划保持排队。
  先检查机箱、采集卡与同步时钟并完成必要的复位，再由设备侧操作员针对实际持有者调用
  ``manager.confirm_recovered(run_id)`` 清除设备端的待核查标记。
  若任务队列也有待核查记录，使用 ``worker.confirm_recovered(run_id)`` 单独确认。
  这两项操作只确认已经完成的检查，不会替操作员执行硬件复位。
* 本版适用于同一台主机上的可信进程和本地目录。SQLite 文件访问权限是信任边界。
  Agent 可通过已批准的计划触发由机台托管的设备，控制归档目录的写权限。
  设备可以经由已有的设备服务远程连接，详见 :doc:`../device/index`。
  多机共享队列、跨资源组原子占用、抢占式中断和自动重放未确认指令均不在本版范围内。
