"""AutoFit 管道端到端测试。"""

import numpy as np
import pytest
from qulab.fit import AutoFit, FitResult
from qulab.fit.models import (ExponentialModel, GaussianModel, LinearModel,
                                SineModel)


class TestAutoFit:
    """AutoFit 基础拟合测试。"""

    def test_gaussian_fit(self, noisy_gaussian_data):
        """测试高斯拟合：参数应在真值附近。"""
        x, y = noisy_gaussian_data
        result = AutoFit(robust=False).fit(x, y, model=GaussianModel())
        assert isinstance(result, FitResult)
        assert result.success
        assert result.r_squared > 0.9
        assert abs(result.params['amplitude'].value - 3.0) < 0.3
        assert abs(result.params['center'].value - 0.5) < 0.2
        assert abs(result.params['sigma'].value - 1.2) < 0.2

    def test_gaussian_robust_fit(self, gaussian_with_outliers):
        """测试鲁棒拟合：应自动排除离群点。"""
        x, y = gaussian_with_outliers
        result = AutoFit(robust=True).fit(x, y, model=GaussianModel())
        assert result.success
        assert result.n_effective < len(x)  # 有离群点被排除
        assert int(np.sum(result.outliers)) > 0
        # 鲁棒拟合应恢复近似正确的参数
        assert abs(result.params['amplitude'].value - 3.0) < 1.0

    def test_linear_fit(self, linear_data):
        """测试线性拟合。"""
        x, y, params = linear_data
        result = AutoFit(robust=False).fit(x, y, model=LinearModel())
        assert result.success
        assert result.r_squared > 0.99
        assert abs(result.params['slope'].value - 2.0) < 0.1
        assert abs(result.params['intercept'].value - 1.0) < 0.1

    def test_sine_fit(self, sine_data):
        """测试正弦拟合。"""
        x, y, params = sine_data
        result = AutoFit(robust=False).fit(x, y, model=SineModel())
        assert result.success
        assert result.r_squared > 0.9
        assert abs(result.params['amplitude'].value - 2.0) < 0.2
        assert abs(result.params['frequency'].value - 0.5) < 0.05

    def test_exponential_fit(self, exponential_data):
        """测试指数拟合。"""
        x, y, params = exponential_data
        result = AutoFit(robust=False).fit(x, y, model=ExponentialModel())
        assert result.success
        assert result.r_squared > 0.9
        assert abs(result.params['amplitude'].value - 5.0) < 1.0
        assert abs(result.params['decay'].value - 3.0) < 1.0

    def test_no_model_raises(self):
        """测试未指定 model 时抛出 ValueError。"""
        fitter = AutoFit()
        with pytest.raises(ValueError):
            fitter.fit(np.array([1, 2]), np.array([3, 4]))


class TestFitResult:
    """FitResult 输出测试。"""

    def test_summary(self, noisy_gaussian_data):
        """测试 summary() 返回非空字符串。"""
        x, y = noisy_gaussian_data
        result = AutoFit(robust=False).fit(x, y, model=GaussianModel())
        s = result.summary()
        assert isinstance(s, str)
        assert 'Gaussian' in s or 'gaussian' in s.lower()
        assert 'R-squared' in s

    def test_predict(self, noisy_gaussian_data):
        """测试 predict() 返回正确形状。"""
        x, y = noisy_gaussian_data
        result = AutoFit(robust=False).fit(x, y, model=GaussianModel())
        x_new = np.linspace(-3, 3, 50)
        y_pred = result.predict(x_new)
        assert y_pred.shape == (50,)

    def test_aic_bic_computed(self, noisy_gaussian_data):
        """测试 AIC/AICc/BIC 已计算且有限。"""
        x, y = noisy_gaussian_data
        result = AutoFit(robust=False).fit(x, y, model=GaussianModel())
        assert np.isfinite(result.aic)
        assert np.isfinite(result.aicc)
        assert np.isfinite(result.bic)
        # AICc 应 >= AIC（小样本修正）
        assert result.aicc >= result.aic
