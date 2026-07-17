"""qulab.fit — 自动化数据拟合模块。

提供智能初始化、鲁棒离群点剔除和模型选择功能。

主要入口：
- AutoFit: 自动拟合引擎
- FitResult: 拟合结果诊断
- 内置模型: GaussianModel, LorentzianModel, ExponentialModel, SineModel 等

Examples:
    >>> from qulab.fit import AutoFit, GaussianModel
    >>> import numpy as np
    >>>
    >>> x = np.linspace(-5, 5, 100)
    >>> y = 3 * np.exp(-(x - 0.5)**2 / (2 * 1.2**2)) + 0.1
    >>>
    >>> result = AutoFit().fit(x, y, model=GaussianModel())
    >>> print(result.summary())
"""

from .models import (BUILTIN_MODELS, CosDecayModel, ExponentialModel,
                     GaussianModel, LinearModel, LorentzianModel,
                     QuadraticModel, SineModel, get_model, list_models)
from .pipeline import AutoFit, FitResult
from .robust import robust_fit
from .selection import ModelSelector, compare_models

__all__ = [
    # Core
    "AutoFit",
    "FitResult",
    # Models
    "GaussianModel",
    "LorentzianModel",
    "ExponentialModel",
    "SineModel",
    "LinearModel",
    "QuadraticModel",
    "CosDecayModel",
    "get_model",
    "list_models",
    "BUILTIN_MODELS",
    # Robust fitting
    "robust_fit",
    # Model selection
    "ModelSelector",
    "compare_models",
]
