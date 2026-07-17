"""鲁棒拟合测试。"""

import numpy as np
import pytest
from qulab.fit.models import GaussianModel
from qulab.fit.robust import _bisquare_weights, _mad_scale, robust_fit


class TestMADScale:
    """MAD 尺度估计测试。"""

    def test_normal_data(self):
        """测试正态分布数据的 MAD 估计。"""
        rng = np.random.RandomState(42)
        r = rng.randn(1000)
        sigma = _mad_scale(r)
        # MAD * 1.4826 应接近 1.0
        assert abs(sigma - 1.0) < 0.1

    def test_outlier_robustness(self):
        """测试 MAD 对离群点不敏感。"""
        rng = np.random.RandomState(42)
        r = rng.randn(100)
        r_with_outliers = np.concatenate([r, [100, -100]])
        sigma_clean = _mad_scale(r)
        sigma_dirty = _mad_scale(r_with_outliers)
        # 添加两个极端离群点不应显著改变 MAD 估计
        assert abs(sigma_dirty - sigma_clean) < 0.5

    def test_zero_mad(self):
        """测试常数输入时返回小的正值。"""
        r = np.ones(10)
        sigma = _mad_scale(r)
        assert sigma > 0


class TestBisquareWeights:
    """Bisquare 权函数测试。"""

    def test_inliers(self):
        """测试小残差获得接近 1 的权重。"""
        r = np.array([0.0, 0.1, -0.2, 0.05])
        w = _bisquare_weights(r)
        assert np.all(w > 0.99)

    def test_outliers(self):
        """测试大残差获得 0 权重。"""
        r = np.array([0.0, 10.0, -8.0, 5.0])
        w = _bisquare_weights(r)
        assert w[0] > 0.99
        assert w[1] == 0.0
        assert w[2] == 0.0
        assert w[3] == 0.0

    def test_boundary(self):
        """测试边界附近的权重在 (0, 1) 之间。"""
        r = np.array([4.0])  # |4.0|/4.685 ≈ 0.854, should be (1-0.854^2)^2
        w = _bisquare_weights(r)
        assert 0 < w[0] < 1


class TestRobustFit:
    """Robust fit 集成测试。"""

    def test_robust_excludes_outliers(self, gaussian_with_outliers):
        """测试鲁棒拟合能排除离群点。"""
        x, y = gaussian_with_outliers
        model = GaussianModel()
        params, weights = robust_fit(model, x, y)
        # 应有部分权重为 0（离群点）
        assert np.any(weights < 1e-6)
        # 大部分点应保持高权重
        assert np.mean(weights > 0.5) > 0.8

    def test_no_outliers(self, noisy_gaussian_data):
        """测试无离群点时鲁棒拟合不影响结果。"""
        x, y = noisy_gaussian_data
        model = GaussianModel()
        params, weights = robust_fit(model, x, y)
        # 没有离群点时，大多数权重应 > 0.5，没有点被完全排除
        assert np.mean(weights > 0.5) > 0.9
        assert not np.any(weights < 1e-6)
        # 参数应接近真值
        assert abs(params['amplitude'].value - 3.0) < 0.5
