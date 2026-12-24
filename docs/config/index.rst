qulab.config 配置与校准历史
===============================

把共享配置和实验放在同一个 ``LocalStorage`` 目录。一台控制机可以按机台、样品或用途给树命名。
每棵树有稳定的 UID，版本从 0 开始。每个快照的 ``source`` 包含树名、UID、版本号和内容摘要。
配置变更只写入数据库。设备命令由实验执行器另行下发。

本地试用
--------

在一个空目录下创建示例树。重复初始化同名树会报冲突。

.. code-block:: bash

   qulab config init --root ./demo --name station --author operator --reason seed \
     --data '{"drives":{"Q8":{"R":{"amp":0.21,"frequency":4700000000}}}}' \
     --rules '{"drives.*.R.amp":{"type":"number","min":0,"max":1,"required":true,"unit":"FS"}}'
   qulab config gui --root ./demo --name station

编辑器仅监听本机回环地址。命令行会显示带临时访问令牌的完整地址，请勿转发。
``--no-browser`` 关闭自动打开浏览器，``--read-only`` 以只读方式打开数据库。
按 / 搜索，选中参数后暂存多项更改，检查差异，填写修改人和理由再提交。
参数历史提供单项回滚，版本历史提供整树回滚。冲突会保留草稿，主动刷新会询问是否丢弃。
大整数超过浏览器精确表示范围时，用 Python 或 CLI 核对原值。

子树模板与引用
--------------

用 ``EntitySpec`` 定义固定子树或同构集合，``FieldSpec`` 描述叶子。
叶子可以是数值、布尔、字符串、数组或指向同一版本中另一个对象的路径。
以下示例在同一存储目录下建立另一棵树。

.. code-block:: python

   from qulab.config import ConfigStore, EntitySpec as E, FieldSpec as F

   port = E("Port", {
       "mode": F(str, choices=["input", "output"], title="方向"),
       "delay": F(float, min=0, unit="s", display_unit="ns",
                  display_scale=1e9, title="延时", default=0.0),
   })
   schema = E("StationV1", {
       "ports": E.map(port, min_items=1, title="端口"),
       "signal": F.ref("Port", match={"mode": "output"}, title="信号输出"),
   })
   tree = ConfigStore.create(
       "./demo", {"ports": {"A": {"mode": "output"}}, "signal": "ports.A"},
       name="typed", schema=schema, author="operator", reason="setup",
   )
   snapshot = tree.snapshot()
   assert snapshot.require("signal") == "ports.A"
   assert snapshot.resolve("signal").delay == 0.0
   assert snapshot.referrers("ports.A") == ("signal",)

.. code-block:: bash

   qulab config resolve --root ./demo --name typed --path signal --revision 0
   qulab config gui --root ./demo --name typed

``EntitySpec.select(by="mode", cases={"input": inputs, "output": outputs})``
根据同级字符串字段选择子树。固定子树拒绝未知键，具名集合可用 ``pattern`` 约束实例名。
字段默认必填，``required=False`` 允许缺项，``nullable=True`` 允许显式空值。
``F(list, items=float, shape=[2, 3])`` 要求两行三列有限数值。
``min``、``max`` 包含端点，``gt``、``lt`` 排除端点。显示值等于存储值乘以
``display_scale``。提交和差异记录使用存储单位。

``schema.instantiate(data)`` 在初始化时填入声明的默认值。历史读取、提交、实验覆盖和扫描绑定
不会隐式补值。提交时一次校验整个候选树，可以同时增加目标与修改引用。
重命名或删除仍被引用的对象会失败。修改共享对象前用 ``referrers`` 查看所有直接使用者。
引用名和实际读取的目标路径都可放入 ``watch``，保护合并时的读取依赖。

模板使用 ``schema.describe()`` 导出纯 JSON 数据。``config.init`` 的 ``template`` 字段
接收该描述，``config.get`` 返回模板和引用索引。模板随版本树、分支和实验计划保存。
离线编辑器读取保存的模板，无需安装定义模板的业务包。换用不兼容的模板时，请创建新树。

路径和规则
----------

配置是有限 JSON 值组成的树。对象的键是非空字符串。数组作为整值替换。
``path_of("rf.box", "gain")`` 生成 ``rf\\.box.gain``，可处理键中的点号和反斜杠。
``snapshot.require(path)`` 在缺失时抛出 KeyError，``query(path, default)`` 可指定缺省值。
``null`` 是有效值，删除使用 Python 的 ``DELETE`` 或命令行的 ``--delete '["path"]'``。
同一补丁中禁止同时替换父节点和它的子项。

创建树时可单独提供路径规则，为当前使用场景进一步限制模板允许的修改范围。
路径规则也可独立用于无模板的树。
通用库允许各机台定义自己的路径。每个通配符 ``*`` 只匹配一层，所有匹配的规则共同生效。

* ``type`` 可选 number、integer、boolean、string、object、array、null。
  ``min`` 和 ``max`` 包含端点，``choices`` 列出合法值。数值以配置的原单位传入。
* ``description`` 和 ``unit`` 供人和工具阅读。单位只用于展示。
* ``required`` 要求每个匹配对象包含该字段。``fixed_paths`` 固定匹配到的路径集合，
  例如规则 ``drives.*`` 可以限制新增或移除比特。``readonly`` 同时固定路径和值。
  替换整棵子树也会校验全部规则。规则在建树时固定，分支继承规则。

多进程写入
----------

.. code-block:: python

   from qulab.config import ConfigStore, ConfigConflict

   tree = ConfigStore.open("./demo", name="station")
   base = tree.snapshot()
   path = "drives.Q8.R.amp"
   try:
       updated = tree.commit(
           {path: 0.23}, expected_revision=base.revision,
           author="agent-a", reason="Q8 Rabi fit", request_key="fit-42",
           rebase=True, watch=["drives.Q8.R.frequency"],
       )
   except ConfigConflict as conflict:
       print(conflict.actual, conflict.paths, tree.diff(base.revision))
       raise

默认要求版本完全相等。只有显式启用 ``rebase`` 且写入路径和 ``watch`` 中的读取依赖都未被触碰，
才能在新版本上提交。祖先、后代以及先改后改回都算触碰。依赖不明确时保留默认行为。
同一事务校验并发布完整补丁，失败不会留下部分更改。空变更拒绝提交。
一次请求重试时复用相同的 ``request_key`` 和参数，返回首次提交的版本。
同一棵树中用同一个键发送不同内容会报冲突。作者是调用者填写的审计信息，权限由本机账号和目录控制。

.. code-block:: bash

   qulab schema config.commit
   qulab call config.get --input '{"root":"./demo","name":"station","path":"drives.Q8.R.amp"}'
   qulab config history --root ./demo --name station --path drives.Q8.R.amp
   qulab config diff --root ./demo --name station --start 0 --end 1
   qulab config rollback --root ./demo --name station --revision 0 --expected-revision 1 \
     --path drives.Q8.R.amp --author operator --reason review

Agent 用 ``qulab call config.commit --input -`` 接收 JSON，参数名使用下划线。
退出码 4 时读取 ``error.details`` 中的当前版本和冲突路径，重新核对读写依赖。
``history`` 可按路径、作者、来源 Run 过滤，使用 ``before`` 翻页。回滚省略路径时恢复整树，
指定路径时仅恢复该值或子树。回滚始终追加版本，保留原记录。用 ``fork`` 从某个版本创建独立候选树。
``merge`` 核对直接子分支的最新版本和父树的预期版本，拒绝分支点以来重叠的父树更改。
合并后下一轮建议从最新主树重新创建分支。

实验与校准发布
--------------

.. code-block:: python

   from qulab.experiment import Archive, Lab

   archive = Archive("./demo")
   lab = Lab(tree, backend, archive)
   plan = lab.prepare(experiment)
   run = lab.run(plan)
   print(run.plan.snapshot.source, run.config_at(0).require(path))
   tree.commit_from_run(run, {path: fitted_amp}, author="agent-a",
                        reason="reviewed Rabi fit", request_key=run.id + "-amp")

这里的 backend、experiment 与 fitted_amp 由实验提供。原有 ``ConfigStore(data)`` 仍是进程内用法。
持久树通过 ``ConfigStore.create(archive.storage, data, name=..., author=..., reason=...)`` 创建。
提交计划和获取执行权时核对配置来源与内容。执行中的扫描使用已冻结的配置，
按基线、实验 overrides、逐点 bindings 的顺序解析。模板也校验覆盖值。附加路径规则只约束版本提交，机台仍需校验实验运行条件。
每个 Run 保存完整基线和来源，离线读取无需查找当前树。

``qulab config run --root ./demo --run-id ID --path drives.Q8.R.amp`` 查看归档基线，
增加 ``--step 0`` 查看该点的输入值。它不代表设备读回。
``config.publish`` 对应 ``commit_from_run``，要求同库中完成且封存的 Run，核对原始基线并严格检查版本。
常规提交的 ``source_run`` 仅是人工填写的来源标签，历史中两类操作分别标为 publish 和 commit。

存储与运行范围
--------------

本地 SQLite 使用 WAL。所有写者通过同一控制机上的 SQLite 事务协调。
不支持在多台主机上直接共享网络盘数据库。记录保存在 ``storage.db`` 内，
每 32 版保存一次 Zstandard 检查点，其间记录前后值。快照重建时校验内容摘要。
``qulab storage backup`` 和 ``restore`` 随本地库一起备份和恢复版本历史。
单个 Run 的导出包包含本次实验计划，整棵树的历史需要使用库级备份。
