"""AutoFit 引擎：FitResult 数据类和 AutoFit 管道编排器。"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field

import numpy as np

from .selection import compute_aic, compute_aicc, compute_bic, compute_r_squared


@dataclass
class FitResult:  # pylint: disable=too-many-instance-attributes,no-member,unsubscriptable-object
    """拟合结果数据类，包含完整的诊断信息。

    注意：model 和 params 为 lmfit 对象，pylint 无法检查其成员。
    运行时这些属性始终可用。

    Attributes:
        model: 使用的 lmfit.Model
        params: 最优参数 lmfit.Parameters
        r_squared: 决定系数 R²
        aic: 赤池信息量准则
        aicc: 小样本修正的 AIC
        bic: 贝叶斯信息量准则
        weights: 每点最终权重（1 = 好点，0 = 剔除）
        outliers: 离群点布尔掩码
        n_effective: 有效数据点数（权重大于 0）
        success: 拟合是否收敛
        message: 状态消息
    """

    model: object  # lmfit.Model
    params: object  # lmfit.Parameters
    r_squared: float
    aic: float
    aicc: float
    bic: float
    weights: np.ndarray
    outliers: np.ndarray
    n_effective: int
    success: bool
    message: str
    x_data: np.ndarray = field(repr=False)
    y_data: np.ndarray = field(repr=False)

    def __repr__(self) -> str:
        status = "converged" if self.success else "failed"
        return (f"FitResult(model={self.model.name!r}, "
                f"n_effective={self.n_effective}, "
                f"r_squared={self.r_squared:.4f}, "
                f"aicc={self.aicc:.2f}, "
                f"status={status!r})")

    def summary(self) -> str:
        """返回格式化的拟合摘要字符串。"""
        lines = [
            f"Fit Result: {self.model.name}",
            f"  Status: {'converged' if self.success else 'FAILED'}",
            f"  Message: {self.message}",
            f"  Effective points: {self.n_effective} "
            f"(total: {len(self.x_data)}, "
            f"outliers: {int(np.sum(self.outliers))})",
            "",
            "  Parameters:",
        ]
        for name in self.model.param_names:
            param = self.params[name]
            lines.append(
                f"    {name}: {param.value:.6g}"
                f"{' ± ' + f'{param.stderr:.6g}' if param.stderr is not None else ''}"
            )
        lines.extend([
            "",
            f"  R-squared:  {self.r_squared:.6f}",
            f"  AIC:        {self.aic:.2f}",
            f"  AICc:       {self.aicc:.2f}",
            f"  BIC:        {self.bic:.2f}",
        ])
        return "\n".join(lines)

    def predict(self, x: np.ndarray) -> np.ndarray:
        """在给定 x 处评估拟合后的模型。

        Args:
            x: 自变量数组

        Returns:
            模型预测值 y
        """
        return self.model.eval(self.params, x=x)

    def plot(self, ax=None, n_points: int = 200, **kwargs):
        """绘制数据和拟合曲线。

        Args:
            ax: matplotlib Axes，None 则使用当前轴
            n_points: 拟合曲线的点数
            **kwargs: 传递给 ax.plot 的额外参数

        Returns:
            matplotlib Axes
        """
        import matplotlib.pyplot as plt  # pylint: disable=import-outside-toplevel

        if ax is None:
            ax = plt.gca()

        x_fit = np.linspace(np.min(self.x_data), np.max(self.x_data), n_points)
        y_fit = self.predict(x_fit)

        # 好点（非离群点）
        good = ~self.outliers if np.any(self.outliers) else np.ones(
            len(self.x_data), dtype=bool)
        bad = self.outliers if np.any(self.outliers) else np.zeros(
            len(self.x_data), dtype=bool)

        if np.any(good):
            ax.plot(self.x_data[good], self.y_data[good], 'o',
                    label='data' if not np.any(bad) else 'inliers',
                    markersize=4)
        if np.any(bad):
            ax.plot(self.x_data[bad], self.y_data[bad], 'x', color='red',
                    label=f'outliers ({int(np.sum(bad))})', markersize=6)

        ax.plot(x_fit, y_fit, '-', label=self.model.name, **kwargs)
        ax.legend()
        return ax


class AutoFit:  # pylint: disable=too-few-public-methods
    """自动拟合引擎。

    对给定的数据和模型执行完整的拟合流程：
    guess → fit → robust reweight → score。

    Args:
        robust: 是否启用鲁棒拟合（MAD + Bisquare 迭代重加权），默认 True
        tune: Bisquare 权函数的调节常数，默认 4.685（95% 高斯效率）
        method: scipy 优化方法，默认 'trf' 用于有界拟合
        max_nfev: 最大函数评估次数，默认 10000

    Examples:
        >>> from qulab.fit import AutoFit
        >>> from qulab.fit.models import GaussianModel
        >>> import numpy as np
        >>>
        >>> x = np.linspace(-5, 5, 100)
        >>> y = 3 * np.exp(-(x - 0.5)**2 / (2 * 1.2**2)) + 0.1
        >>> y += np.random.randn(100) * 0.05
        >>>
        >>> fitter = AutoFit()
        >>> result = fitter.fit(x, y, model=GaussianModel())
        >>> print(result.summary())
    """

    def __init__(
        self,
        robust: bool = True,
        tune: float = 4.685,
        method: str = 'trf',
        max_nfev: int = 10000,
    ):
        self.robust = robust
        self.tune = tune
        self.method = method
        self.max_nfev = max_nfev

    def fit(
        self, x: np.ndarray, y: np.ndarray, model=None, params=None
    ) -> FitResult:
        """执行拟合。

        Args:
            x: 自变量数据
            y: 因变量数据
            model: lmfit.Model 实例（如果构造时未指定）
            params: lmfit.Parameters 初始值，None 则自动 guess

        Returns:
            FitResult 包含拟合结果和诊断信息

        Raises:
            ValueError: 如果未指定模型
        """
        if model is None:
            raise ValueError("必须指定 model 参数")

        x = np.asarray(x, dtype=float)
        y = np.asarray(y, dtype=float)

        # 自动 guess 初始参数
        if params is None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                params = model.guess(y, x=x)

        # 执行拟合
        if self.robust:
            from .robust import robust_fit as _robust_fit  # pylint: disable=import-outside-toplevel
            params, weights_result = _robust_fit(
                model,
                x,
                y,
                params=params,
                tune=self.tune,
                method=self.method,
                max_nfev=self.max_nfev,
            )
        else:
            model.fit(
                y,
                params=params,
                x=x,
                method=self.method,
                max_nfev=self.max_nfev,
            )
            weights_result = np.ones(len(y))

        # 获取最终结果
        final_result = model.fit(
            y,
            params=params,
            x=x,
            method=self.method,
            max_nfev=self.max_nfev,
            weights=weights_result,
        )
        params = final_result.params
        y_fit = model.eval(params, x=x)
        residuals = y - y_fit

        # 计算诊断量
        k = len(model.param_names)  # 参数个数
        n = len(x)
        sse = np.sum(weights_result * residuals**2)

        r_squared, _ = compute_r_squared(y, y_fit, k)
        aic_val = compute_aic(n, sse, k)
        aicc_val = compute_aicc(aic_val, n, k)
        bic_val = compute_bic(n, sse, k)

        # 确定离群点
        outliers = weights_result < 1e-6
        n_effective = int(np.sum(weights_result > 0))

        return FitResult(
            model=model,
            params=params,
            r_squared=r_squared,
            aic=aic_val,
            aicc=aicc_val,
            bic=bic_val,
            weights=np.asarray(weights_result),
            outliers=np.asarray(outliers),
            n_effective=n_effective,
            success=final_result.success,
            message=final_result.message or "",
            x_data=x,
            y_data=y,
        )
