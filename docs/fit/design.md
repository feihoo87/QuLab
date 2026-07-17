# qulab.fit — AutoFit Engine 设计文档

## 概述

`qulab.fit` 是 QuLab 的自动化数据拟合模块，解决实验数据分析中三个核心问题：

1. **自动寻找初值** — 模型特定的 `guess()` + lmfit 内建初值策略
2. **自动去坏点** — 基于 MAD 尺度估计的 Bisquare 迭代重加权
3. **多模型自动选择** — AIC/AICc/BIC 信息准则

基于 `lmfit` 构建，提供预配置的内置模型和 AutoFit 管道引擎。

## 架构

```
用户代码
  │
  ▼
AutoFit.fit(x, y, model)
  │
  ├── model.guess(y, x=x)           # lmfit 自动初值猜测
  │
  ├── robust_fit() [可选]            # Bisquare 迭代重加权
  │     └── 收敛? → 最终权重
  │
  ├── model.fit()                    # lmfit 最终加权拟合
  │
  └── 计算诊断量
       ├── R²
       ├── AIC / AICc / BIC
       └── 离群点掩码
            │
            ▼
         FitResult
```

## 模块结构

```
qulab/fit/
├── __init__.py          # 公开 API
├── pipeline.py          # FitResult + AutoFit 引擎
├── models.py            # 内置模型工厂（基于 lmfit）
├── robust.py            # MAD + Bisquare 迭代重加权
├── selection.py         # 模型选择（AIC/BIC）
└── _bridge.py           # DataPicker 桥接（向后兼容）
```

## 内置模型

| 工厂函数 | 公式 | 参数 |
|---------|------|------|
| `GaussianModel()` | `A*exp(-(x-mu)^2/(2*s^2)) + off` | amplitude, center, sigma, offset |
| `LorentzianModel()` | `A/(1+((x-mu)/g)^2) + off` | amplitude, center, gamma, offset |
| `ExponentialModel()` | `A*exp(-x/decay) + off` | amplitude, decay, offset |
| `SineModel()` | `A*sin(2*pi*f*x + phi) + off` | amplitude, frequency, phase, offset |
| `CosDecayModel()` | `A*exp(-x/tau)*cos(2*pi*f*x+phi) + off` | amplitude, decay, frequency, phase, offset |
| `LinearModel()` | `slope*x + intercept` | slope, intercept |
| `QuadraticModel()` | `a*x^2 + b*x + c` | a, b, c |

## 鲁棒拟合算法

### Bisquare 迭代重加权 (IRLS)

1. 初始 LS 拟合（所有点等权）
2. 计算残差 rᵢ = yᵢ − f(xᵢ)
3. MAD 尺度估计：σ̂ = 1.4826 × median(|rᵢ|)
4. Bisquare 权重：
   - uᵢ = |rᵢ| / (4.685 × σ̂)
   - wᵢ = (1 − uᵢ²)²  (|uᵢ| < 1)
   - wᵢ = 0            (|uᵢ| ≥ 1)
5. 加权 LS 重新拟合
6. 重复 2-5 直到权重收敛

### 常数选择

- **1.4826**：MAD 归一化因子，使 σ̂ 对正态分布一致
- **4.685**：Tukey Bisquare 调节常数，保证 95% 高斯效率

这些值来自稳健统计理论，在所有场景通用，无需用户调整。

## 模型选择

- **AIC** = n·ln(SSE/n) + 2k
- **AICc** = AIC + 2k(k+1)/(n−k−1)（小样本修正，默认）
- **BIC** = n·ln(SSE/n) + k·ln(n)

AICc 为默认准则——实验数据通常数据点有限，小样本修正更重要。

## DataPicker 集成

`set_fitter()` 签名已扩展，同时支持旧 API 和新 API：

```python
# 新用法（推荐）
picker.set_fitter(model=GaussianModel())

# 旧用法（兼容）
picker.set_fitter(my_func, min_points=4)
```

旧函数会被自动包装为 lmfit.Model。

## 性能考虑

- **lmfit 基础**：lmfit 内建的 `fit()` 使用 scipy.optimize，性能与之前相同
- **鲁棒拟合开销**：迭代重加权每次迭代一次 fit，通常 3-5 次收敛，开销为 3-5 倍
- **模型选择开销**：每个候选模型独立拟合，时间线性增长
- **默认不启用鲁棒**：在 DataPicker 中，`robust=False` 可关闭鲁棒拟合以提升响应速度

## 扩展

添加自定义模型：

```python
import lmfit

def my_model(x, amp, tau, off):
    return amp * np.exp(-x**2 / tau**2) + off

model = lmfit.Model(my_model, independent_vars=['x'])
result = AutoFit().fit(x, y, model=model)
```

添加自定义模型到注册表：

```python
from qulab.fit.models import BUILTIN_MODELS
BUILTIN_MODELS['my_model'] = lambda: model
```
