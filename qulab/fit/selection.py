"""模型选择：AIC、AICc、BIC 计算和 ModelSelector。"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


def compute_r_squared(
    y: np.ndarray, y_fit: np.ndarray, k: int
) -> tuple[float, float]:
    """计算 R² 和调整后的 R²。

    R² = 1 - SS_res / SS_tot
    Adjusted R² = 1 - (1 - R²) * (n - 1) / (n - k - 1)

    Args:
        y: 原始数据
        y_fit: 模型预测值
        k: 参数个数

    Returns:
        (r_squared, adjusted_r_squared)
    """
    ss_res = np.sum((y - y_fit) ** 2)
    ss_tot = np.sum((y - np.mean(y)) ** 2)
    n = len(y)
    if ss_tot == 0:
        return 1.0, 1.0
    r2 = 1 - ss_res / ss_tot
    adj_r2 = 1 - (1 - r2) * (n - 1) / max(n - k - 1, 1)
    return r2, adj_r2


def compute_aic(n: int, sse: float, k: int) -> float:
    """赤池信息量准则。

    AIC = n * ln(SSE / n) + 2 * k

    对 OLS 回归，这是简化形式（忽略常数项）。
    值越小越好。

    Args:
        n: 数据点数
        sse: 残差平方和
        k: 模型参数个数

    Returns:
        AIC 值（绝对值无意义，仅用于比较）
    """
    if n == 0 or sse <= 0:
        return float('inf')
    return n * np.log(sse / n) + 2 * k


def compute_aicc(aic_val: float, n: int, k: int) -> float:
    """小样本修正的 AIC。

    AICc = AIC + 2*k*(k + 1) / (n - k - 1)

    当 n/k < 40 时推荐使用 AICc 而非 AIC。

    Args:
        aic_val: 原始 AIC 值
        n: 数据点数
        k: 参数个数

    Returns:
        AICc 值，无法计算时返回 inf
    """
    if n - k - 1 <= 0:
        return float('inf')
    return aic_val + 2 * k * (k + 1) / (n - k - 1)


def compute_bic(n: int, sse: float, k: int) -> float:
    """贝叶斯信息量准则。

    BIC = n * ln(SSE / n) + k * ln(n)

    比 AIC 对参数个数惩罚更重，倾向选择更简单的模型。

    Args:
        n: 数据点数
        sse: 残差平方和
        k: 参数个数

    Returns:
        BIC 值，越小越好
    """
    if n == 0 or sse <= 0:
        return float('inf')
    return n * np.log(sse / n) + k * np.log(n)


@dataclass
class ModelSelector:
    """自动模型选择器。

    对每个候选模型执行拟合，按指定准则排序，选出最优模型。

    Args:
        models: 候选 lmfit.Model 实例列表
        criterion: 选择准则，'aic'、'aicc' 或 'bic'，默认 'aicc'
        robust: 是否启用鲁棒拟合
        fit_kwargs: 传递给 AutoFit.fit() 的额外参数

    Examples:
        >>> from qulab.fit import ModelSelector, GaussianModel, LorentzianModel
        >>> import numpy as np
        >>>
        >>> x = np.linspace(-5, 5, 100)
        >>> y = 3 * np.exp(-(x - 0.5)**2 / (2 * 1.2**2)) + 0.1
        >>>
        >>> selector = ModelSelector([GaussianModel(), LorentzianModel()])
        >>> best, all_results = selector.select(x, y)
        >>> print(f"Best: {best.model.name}")
    """

    models: list
    criterion: str = 'aicc'
    robust: bool = True
    fit_kwargs: dict = field(default_factory=dict)

    def select(self, x: np.ndarray, y: np.ndarray):
        """执行模型选择和拟合。

        Args:
            x: 自变量
            y: 因变量

        Returns:
            (best_result, all_results_dict)
            其中 all_results_dict 是 {model_name: FitResult} 字典

        Raises:
            RuntimeError: 如果所有模型都拟合失败
        """
        from .pipeline import AutoFit

        results: dict[str, object] = {}

        for model in self.models:
            try:
                fitter = AutoFit(robust=self.robust, **self.fit_kwargs)
                results[model.name] = fitter.fit(x, y, model=model)
            except (RuntimeError, ValueError, TypeError):
                continue

        if not results:
            raise RuntimeError("所有模型都拟合失败")

        return compare_models(results, self.criterion)


def compare_models(results: dict, criterion: str = 'aicc'):
    """比较多个拟合结果，按指定准则排序。

    Args:
        results: {model_name: FitResult} 字典
        criterion: 'aic', 'aicc', 或 'bic'

    Returns:
        (best_result, all_results) — best_result 是最优 FitResult，
        all_results 是包含 _selection_delta 的字典
    """
    if not results:
        raise ValueError("没有可供比较的拟合结果")

    # 过滤无效结果
    valid = {}
    for name, r in results.items():
        val = getattr(r, criterion, None)
        if val is not None and np.isfinite(val):
            valid[name] = val

    if not valid:
        raise RuntimeError("没有有效的模型拟合结果可用于比较")

    # 排序（值越小越好）
    best_name = min(valid, key=valid.get)
    return results[best_name], results
