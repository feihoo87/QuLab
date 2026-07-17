"""鲁棒拟合：MAD 尺度估计 + Bisquare 迭代重加权最小二乘。

核心算法无需用户指定阈值——使用统计理论推导的通用值：
- MAD 归一化因子 1.4826（正态分布一致性）
- Bisquare tuning constant 4.685（保证 95% 高斯效率）
"""

from __future__ import annotations

import warnings
import numpy as np


def _bisquare_weights(r: np.ndarray, c: float = 4.685) -> np.ndarray:
    """Tukey Bisquare 权函数。

    w = (1 - (r/c)^2)^2   当 |r| < c
    w = 0                 当 |r| >= c

    Args:
        r: 归一化残差 r_i / sigma_hat
        c: 调节常数，默认 4.685（95% 高斯效率）

    Returns:
        权重数组，范围 [0, 1]
    """
    u = np.abs(r) / c
    w = np.zeros_like(r)
    mask = u < 1
    w[mask] = (1 - u[mask]**2)**2
    return w


def _mad_scale(residuals: np.ndarray) -> float:
    """用 MAD 估计残差的鲁棒尺度。

    sigma_hat = 1.4826 * median(|r_i - median(r_i)|)

    1.4826 是正态分布的一致性因子。
    """
    med = np.median(residuals)
    mad = np.median(np.abs(residuals - med))
    return max(mad * 1.4826, 1e-10)


def robust_fit(
    model,
    x: np.ndarray,
    y: np.ndarray,
    params=None,
    tune: float = 4.685,
    max_iter: int = 50,
    tol: float = 1e-8,
    method: str = 'trf',
    max_nfev: int = 10000,
) -> tuple:
    """Bisquare 迭代重加权最小二乘拟合。

    算法流程：
    1. 初始拟合（所有点等权）
    2. 计算残差，用 MAD 估计尺度 sigma_hat
    3. 计算 Bisquare 权重
    4. 加权重新拟合
    5. 重复 2-4 直到权重收敛

    Args:
        model: lmfit.Model 实例
        x: 自变量
        y: 因变量
        params: 初始参数，None 则自动 guess
        tune: Bisquare 调节常数，默认 4.685
        max_iter: 最大迭代次数
        tol: 权重变化收敛阈值
        method: scipy 优化方法
        max_nfev: 最大函数评估次数

    Returns:
        (final_params, final_weights)
    """
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    weights = np.ones(len(y))

    if params is None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            params = model.guess(y, x=x)

    prev_weights = weights.copy()

    for _ in range(max_iter):
        # 加权拟合
        result = model.fit(
            y,
            params=params,
            x=x,
            weights=weights,
            method=method,
            max_nfev=max_nfev,
        )
        params = result.params

        # 计算残差和鲁棒尺度
        y_fit = model.eval(params, x=x)
        residuals = y - y_fit
        sigma_hat = _mad_scale(residuals)

        # 归一化残差并计算新权重
        normalized_r = residuals / sigma_hat
        weights = _bisquare_weights(normalized_r, c=tune)

        # 检查收敛
        if np.max(np.abs(weights - prev_weights)) < tol:
            break
        prev_weights = weights.copy()

    return params, weights
