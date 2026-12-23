实验档案检索与迁移
==================

以下命令从 QuLab 根目录执行，示例只使用合成数据。目录参数指向包含 ``storage.db`` 和 ``datasets/`` 的目录。
可以先用 ``uv run python -m qulab.experiment.demo .cache/experiment-p0`` 创建两轮 S21。

共用本地存储
------------

.. code-block:: python

   from qulab.experiment import Archive
   from qulab.storage import LocalStorage, verify_storage

   store = LocalStorage(".cache/experiment-p0", read_only=True)
   archive = Archive(store)
   hit = archive.search(limit=1, execution="completed", storage="sealed")[0]
   run = archive.open(hit["id"])
   native = store.get_dataset(run.dataset_id)
   assert native.description["run_id"] == run.id
   print(native.keys())
   print(verify_storage(store.base_path, full=True))

``Archive(root)`` 和 ``Archive(LocalStorage(root))`` 都支持新建或写入。
``run.dataset`` 按一维逻辑点号提供原生数组，例如 ``run.dataset.get_array("iq_avg").at((20,))``。
``run.data`` 把相同的字节解释成命名维度、有效性和贡献数。原生数据集的整数 ID 只在本地有效，
导出导入保留 Run ID，在目标库重新分配数据集 ID。实验归档管理样本的写入和封存。

执行时逐点提交，确保单点的全部字段与尝试状态同步可见。封存只合并连续的范围索引，
不会复制数组。读取完整字段时按块顺序访问，读取部分点时直接定位对应样本。
运行记录、文档和普通扫描共享 SQLite 写入锁。可用下文的整库备份命令一起保存数据库和数据文件。

可在创建运行时传入 ``lab.run(experiment, machine="rig-1", sample="chip-A")``。
两项均可省略。用 ``archive.search(machine="rig-1", sample="chip-A")`` 筛选。
``run.dataset.owner_run`` 保存运行 ID，机台和样品分别在 ``run.dataset.machine``
与 ``run.dataset.sample``。归档交换保留这些标识。重复提交同一工作流键时，
若显式给出的机台或样品与原记录不同，将报冲突。

检索和读取
----------

.. code-block:: python

   from qulab.experiment import Archive, FieldView

   db = Archive(".cache/experiment-p0", read_only=True)
   filters = dict(name="S21", key="coarse", execution="completed",
                  readout=["Q0", "Q1"], field="iq_avg",
                  where={"request.repeats": 3,
                         "config.Q0.Measure.frequency": slice(6.6e9, 6.8e9)})
   print(db.count(**filters))
   hits = db.search(**filters, limit=5)
   run = db.open(hits[0]["id"])
   print(run.data.describe("iq_avg"))
   print(run.config_at(20).require("Q1.Measure.frequency"))
   print(run.evidence(20))

   trace = run.data.read("iq_avg", isel={"repeat": 1},
                          sel={"readout": "Q1", "df": slice(-1e6, 1e6)})
   assert trace.dims == ("df",)
   assert trace.values.shape == (5,)
   print(trace.coords["df"], trace.attrs["coord_units"]["df"])
   print(trace.values, trace.valid, trace.n_valid)
   print(trace.attrs["fixed"])

``search`` 返回摘要列表，默认最新在前，按开始时间和 ID 稳定排序。使用
``limit``、``offset`` 翻页，或用 ``iter_ids(**filters)`` 顺序遍历匹配的 ID。
``count``、``search``、``iter_ids`` 和 ``export_runs`` 共享以下筛选条件。不同条件取交集。

* ``id, plan_id, name, program, target, machine, sample, shots, workflow, key, execution, storage``
  均支持精确匹配，传列表时匹配任一值。
* ``field, axis, readout, tags`` 接受一个字符串或字符串列表，列表内各项必须同时存在。
  ``attempt="failed"`` 会找到发生过失败尝试、最后可能成功的 Run。
* ``since`` 含起点，``until`` 不含终点。传入含时区的 ISO 时间或 datetime。
  ``text`` 在 ID、名称、程序、目标、工作流、请求键和错误中按字面子串搜索。
* ``where`` 支持 ``config.``、``request.``、``inputs.``、``overrides.`` 路径。
  精确值区分 JSON 类型，数字区间使用含两端的 slice。config 指冻结的基线。
  单点覆盖后的值请读 ``run.config_at(step_id)``。动态路径查询需要解析候选计划。
* 可写的 ``Archive(root)`` 提供 ``set_tags(run.id, ["cooldown-01", "reviewed"])``。
  该方法替换整个标签集合，传空列表清除。标签独立于计划和采集事实。
  ``db.inspect(run.id)`` 可查看当前标签和各类尝试计数。

``read`` 先从有索引的逻辑点号取出所需字段，再裁剪每点内部的 shot、读出等维度。
``run.data["iq_avg"]`` 会装载整个字段，适合多次分析同一份小数据。
``isel`` 使用 Python 索引、列表或切片，允许负下标和反向步长。
``sel`` 接受精确标签、标签列表和包含两端的区间。坐标重复时用位置或区间消除歧义。
多个列表按各维正交选择，整数或单个标签去掉对应维度，选择值保留在 ``attrs["fixed"]``。

只需要少数点时可以调用 ``run.data.at(20, fields="iq_avg")``。
大数据分析可用 ``for result in run.data.points(fields=["iq_avg"]): ...``
按记录顺序逐点读取。跳过、未执行和失败的点在有效性掩码中都不会当作零，
具体原因见 ``run.attempts(step_id)``。打开中断的档案需显式传 ``allow_partial=True``。
需要控制返回规模时给 ``read`` 传入 ``max_elements=64`` 等正整数。程序在解码前检查
所选元素数与每条坐标向量的长度，超出时抛出 ``ValueError``。默认不限。
没有任何测量值的字段可查描述，读取数组时会抛出 KeyError。

切片文件与整批迁移
------------------

.. code-block:: python

   from pathlib import Path
   from tempfile import TemporaryDirectory

   with TemporaryDirectory() as tmp:
       path = Path(tmp)
       trace.to_csv(path / "q1.csv")
       trace.to_npz(path / "q1.npz")
       q1 = FieldView.from_npz(path / "q1.npz")
       assert q1.attrs["run_id"] == run.id

       single = run.export(path / "coarse")
       restored = Archive(path / "one").import_run(single)
       assert restored.plan.plan_id == run.plan.plan_id

       batch = db.export_runs(path / "workflow", workflow=run.info["workflow"])
       target = Archive(path / "copy")
       ids = target.import_runs(batch)
       assert ids == target.import_runs(batch)

* CSV 逐元素展开，复数拆成 real 和 imag。缺失值留空，同时写入有效性、贡献数、固定标签、
  Run ID 和字段名。CSV 用于查看与外部分析，无法恢复整个实验。
* NPZ 保存所选数组、坐标、单位、掩码、计数及其已知性、固定标签和来源。
  ``FieldView.from_npz`` 禁用 pickle，返回分析视图，不创建 Run。
* ``run.export`` 只导出已封存的档案，包括已封存的取消、未知和失败结局。
  ``export_runs`` 默认选择全部封存记录，按筛选条件逐个写入。导出目的路径必须尚不存在。
  单个目录含 0.1 清单、摘要、分块对象、计划与执行日志附件，包含原始配置快照，
  对外共享前请核对快照内容。批量目录另有索引及各清单摘要。
* 导入核对版本、摘要、计划、维度、尝试顺序、掩码和数量。一批在同一个 SQLite 事务内完成，
  冲突或损坏时整批回滚。同一份已导入档案再次导入时复用 ID。其他同 ID 或同工作流键冲突会报错。
  不触发测量，不自动改写主配置。摘要用于检查内容一致性，来源可信性需另外判断。
* 支持本模块生成的带计划及日志附件的 0.1 档案，以及此前 S21、T1Probe 的完整计划档案。
  旧版未记录的逐点时间保留为空。缺少 QuLab 计划附件的外部清单、旧 Quark RID 库和厂商文件
  尚需转换器。通用档案的数值类型范围遵循 0.1，未提供的设备证据不会从计划推测。

命令行
------

日常使用推荐 :doc:`../cli/index` 中的 ``qulab runs``。Agent 可通过 ``qulab schema``
发现参数和副作用，通过 ``qulab call`` 获取版本化 JSON。以下模块入口仍支持按筛选条件整批导出。

.. code-block:: bash

   root=.cache/experiment-p0
   uv run python -m qulab.experiment "$root" search --filters '{"name":"S21","readout":"Q2"}'
   uv run python -m qulab.experiment "$root" inspect RUN_ID
   uv run python -m qulab.experiment "$root" read RUN_ID iq_avg .cache/q1.csv \
       --isel '{"repeat":1}' --sel '{"readout":"Q1","df":{"start":-1000000,"stop":1000000}}'
   uv run python -m qulab.experiment "$root" export .cache/s21-batch --filters '{"name":"S21"}'
   uv run python -m qulab.experiment .cache/other import .cache/s21-batch

将 RUN_ID 替换成检索结果中的 id。单次导出使用 ``export PATH --id RUN_ID``。
检索、读取和导出使用只读连接，导入会创建或更新目标库。
旧版独立 ``runs.sqlite3`` 采用 NPZ 或 QLF1 格式，可通过迁移命令导入全新目录。
暂停写入后再迁移。使用可信来源，目标目录须尚不存在。

.. code-block:: bash

   uv run python -m qulab.storage migrate old new --dry-run
   uv run python -m qulab.storage migrate old new --compression zstd
   uv run python -m qulab.storage backup new snapshots
   uv run python -m qulab.storage backups snapshots
   uv run python -m qulab.storage restore snapshots recovered


对外交换仍使用 0.1 目录格式。检查统一存储可运行
``uv run python -m qulab.storage check -d .cache/experiment-p0 --full``。
