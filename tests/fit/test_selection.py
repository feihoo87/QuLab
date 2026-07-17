"""模型选择测试。"""

import numpy as np
import pytest
from qulab.fit.models import GaussianModel, LinearModel, LorentzianModel
from qulab.fit.selection import (ModelSelector, compare_models, compute_aic,
                                   compute_aicc, compute_bic, compute_r_squared)


class TestMetrics:
    """信息准则计算测试。"""

    def test_r_squared_perfect(self):
        """测试完美拟合 R² = 1。"""
        y = np.array([1.0, 2.0, 3.0])
        y_fit = np.array([1.0, 2.0, 3.0])
        r2, adj_r2 = compute_r_squared(y, y_fit, k=2)
        assert r2 == 1.0
        assert adj_r2 == 1.0

    def test_r_squared_poor(self):
        """测试差拟合 R² < 1。"""
        y = np.array([1.0, 2.0, 3.0, 4.0])
        y_fit = np.array([2.0, 3.0, 4.0, 5.0])
        r2, _ = compute_r_squared(y, y_fit, k=2)
        assert r2 < 1.0

    def test_aic_smaller_is_better(self):
        """测试 AIC 越小越好（相同数据不同残差）。"""
        rss_good, rss_bad = 0.1, 10.0
        aic_good = compute_aic(100, rss_good, 3)
        aic_bad = compute_aic(100, rss_bad, 3)
        assert aic_good < aic_bad

    def test_bic_penalizes_more_params(self):
        """测试 BIC 对参数多的模型惩罚更重。"""
        rss = 1.0
        bic_few = compute_bic(100, rss, k=3)
        bic_many = compute_bic(100, rss, k=6)
        assert bic_many > bic_few

    def test_aicc_gt_aic(self):
        """测试 AICc >= AIC。"""
        aic_val = compute_aic(20, 1.0, 5)
        aicc_val = compute_aicc(aic_val, 20, 5)
        assert aicc_val > aic_val


class TestModelSelector:
    """ModelSelector 测试。"""

    def test_selects_gaussian_over_linear(self, noisy_gaussian_data):
        """测试对高斯数据选择高斯模型而非线性模型。"""
        x, y = noisy_gaussian_data
        selector = ModelSelector(
            [GaussianModel(), LinearModel()],
            criterion='aicc',
            robust=False,
        )
        best, _ = selector.select(x, y)
        assert 'gaussian' in best.model.name.lower()

    def test_compare_models_ranks(self):
        """测试 compare_models 排序功能。"""
        from qulab.fit import AutoFit

        x = np.linspace(-5, 5, 50)
        y = 3.0 * np.exp(-(x - 0.5)**2 / (2 * 1.2**2)) + 0.1

        results = {}
        for model in [GaussianModel(), LinearModel()]:
            fitter = AutoFit(robust=False)
            results[model.name] = fitter.fit(x, y, model=model)

        best, _ = compare_models(results, 'aicc')
        assert 'gaussian' in best.model.name.lower()
