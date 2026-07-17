qulab.fit — 自动化数据拟合
============================

``qulab.fit`` 提供智能初始化、鲁棒离群点剔除和模型选择的数据拟合功能。

.. toctree::
   :maxdepth: 2

   design

快速开始
--------

.. code-block:: python

   import numpy as np
   from qulab.fit import AutoFit, GaussianModel

   x = np.linspace(-5, 5, 100)
   y = 3.0 * np.exp(-(x - 0.5)**2 / (2 * 1.2**2)) + 0.1
   y += np.random.randn(100) * 0.05

   result = AutoFit().fit(x, y, model=GaussianModel())
   print(result.summary())

含离群点数据的鲁棒拟合
----------------------

.. code-block:: python

   # 注入离群点
   y_noisy = y.copy()
   y_noisy[::10] += np.random.randn(10) * 10

   result = AutoFit(robust=True).fit(x, y_noisy, model=GaussianModel())
   print(f"有效点: {result.n_effective}/{len(x)}，离群点: {int(np.sum(result.outliers))}")

自动模型选择
------------

.. code-block:: python

   from qulab.fit import ModelSelector, GaussianModel, LorentzianModel

   selector = ModelSelector(
       [GaussianModel(), LorentzianModel()],
       criterion='aicc',
   )
   best, all_results = selector.select(x, y)
   print(f"最优模型: {best.model.name}")

DataPicker 集成
---------------

.. code-block:: python

   import matplotlib.pyplot as plt
   from qulab.visualization.widgets import DataPicker
   from qulab.fit.models import SineModel

   fig, ax = plt.subplots()
   ax.plot(x, np.sin(x))

   picker = DataPicker(ax, initial_points=([0, 1, 2], [0, 0.8, 0]))
   picker.set_fitter(model=SineModel(), min_points=4)
   plt.show()

   # 选取点后自动拟合，结果：
   result = picker.namespace.get('fit_result')
   print(result.summary())

API 参考
--------

.. py:class:: AutoFit(robust=True, tune=4.685, method='trf', max_nfev=10000)

   自动拟合引擎。

   :param robust: 是否启用鲁棒拟合
   :param tune: Bisquare 调节常数，默认 4.685
   :param method: scipy 优化方法，默认 'trf'
   :param max_nfev: 最大函数评估次数

   .. py:method:: fit(x, y, model=None) -> FitResult

      执行拟合。

      :param x: 自变量
      :param y: 因变量
      :param model: lmfit.Model 实例
      :returns: FitResult

.. py:class:: FitResult

   拟合结果，包含完整诊断信息。

   .. py:attribute:: model
   .. py:attribute:: params
   .. py:attribute:: r_squared
   .. py:attribute:: aic
   .. py:attribute:: aicc
   .. py:attribute:: bic
   .. py:attribute:: weights: np.ndarray
   .. py:attribute:: outliers: np.ndarray
   .. py:attribute:: n_effective: int
   .. py:attribute:: success: bool

   .. py:method:: summary() -> str
   .. py:method:: predict(x: np.ndarray) -> np.ndarray
   .. py:method:: plot(ax=None, n_points=200)

.. py:class:: ModelSelector(models, criterion='aicc', robust=True)

   自动模型选择器。

   .. py:method:: select(x, y) -> tuple[FitResult, dict]

内置模型工厂
------------

.. py:function:: GaussianModel() -> lmfit.Model
.. py:function:: LorentzianModel() -> lmfit.Model
.. py:function:: ExponentialModel() -> lmfit.Model
.. py:function:: SineModel() -> lmfit.Model
.. py:function:: CosDecayModel() -> lmfit.Model
.. py:function:: LinearModel() -> lmfit.Model
.. py:function:: QuadraticModel() -> lmfit.Model

.. py:function:: get_model(name: str) -> lmfit.Model

   根据名称获取模型。

.. py:function:: list_models() -> list[str]

   列出所有已注册的模型名称。
