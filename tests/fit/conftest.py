"""fit 模块测试 fixtures。"""

import numpy as np
import pytest


@pytest.fixture
def gaussian_data():
    """纯净高斯数据。"""
    x = np.linspace(-5, 5, 100)
    true_params = {'amplitude': 3.0, 'center': 0.5, 'sigma': 1.2, 'offset': 0.1}
    y = (3.0 * np.exp(-(x - 0.5) ** 2 / (2 * 1.2 ** 2)) + 0.1)
    return x, y, true_params


@pytest.fixture
def noisy_gaussian_data():
    """含噪声的高斯数据。"""
    x = np.linspace(-5, 5, 100)
    y = 3.0 * np.exp(-(x - 0.5) ** 2 / (2 * 1.2 ** 2)) + 0.1
    y += np.random.RandomState(42).randn(100) * 0.05
    return x, y


@pytest.fixture
def gaussian_with_outliers():
    """含离群点的高斯数据。"""
    rng = np.random.RandomState(42)
    x = np.linspace(-5, 5, 100)
    y = 3.0 * np.exp(-(x - 0.5) ** 2 / (2 * 1.2 ** 2)) + 0.1
    y += rng.randn(100) * 0.05
    # 注入 10 个离群点
    y[rng.choice(100, 10, replace=False)] += rng.randn(10) * 10
    return x, y


@pytest.fixture
def sine_data():
    """纯净正弦数据。"""
    x = np.linspace(0, 10, 200)
    true_params = {'amplitude': 2.0, 'frequency': 0.5, 'phase': 0.3, 'offset': 0.5}
    y = 2.0 * np.sin(2 * np.pi * 0.5 * x + 0.3) + 0.5
    return x, y, true_params


@pytest.fixture
def exponential_data():
    """纯净指数衰减数据。"""
    x = np.linspace(0, 10, 100)
    true_params = {'amplitude': 5.0, 'decay': 3.0, 'offset': 0.2}
    y = 5.0 * np.exp(-x / 3.0) + 0.2
    return x, y, true_params


@pytest.fixture
def linear_data():
    """纯净线性数据。"""
    x = np.linspace(0, 10, 50)
    true_params = {'slope': 2.0, 'intercept': 1.0}
    y = 2.0 * x + 1.0
    return x, y, true_params
