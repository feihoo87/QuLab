"""DataPicker 桥接层。

将旧 set_fitter API（裸函数）与新 AutoFit 引擎对接。
"""

from __future__ import annotations

import numpy as np


def _probe_n_params(fit_func) -> int:
    """探测函数需要的参数个数。"""
    test_x = np.array([0.0])
    for n in range(1, 20):
        try:
            fit_func(test_x, *np.zeros(n))
            return n
        except TypeError:
            continue
    return 1


def make_model_from_func(fit_func, param_names=None):
    """将普通拟合函数包装为 lmfit.Model。

    动态生成一个具有明确参数签名的包装函数，使 lmfit 可以正确解析参数名。

    Args:
        fit_func: 签名为 fit_func(x, *params) -> y 的函数
        param_names: 可选参数名列表，如 ['a', 'b', 'c']

    Returns:
        lmfit.Model 实例
    """
    import lmfit  # pylint: disable=import-outside-toplevel

    n_params = _probe_n_params(fit_func)
    if param_names is None:
        param_names = [f'p{i}' for i in range(n_params)]
    elif len(param_names) != n_params:
        param_names = [f'p{i}' for i in range(n_params)]

    # 动态生成具有显式参数签名的包装函数
    args_str = ', '.join(param_names)
    code = (
        f'def _wrapped(x, {args_str}):\n'
        f'    return _fit_func(x, {args_str})\n'
    )
    namespace = {'_fit_func': fit_func}
    exec(code, namespace)  # pylint: disable=exec-used
    wrapper = namespace['_wrapped']

    m = lmfit.Model(wrapper, independent_vars=['x'])

    # 添加基于数据范围的简单 guess
    def _guess(data, x, **_):
        y_range = np.ptp(data) if len(data) > 0 else 1.0
        x_range = np.ptp(x) if len(x) > 0 else 1.0
        guess_kwargs = {}
        for i, name in enumerate(param_names):
            if i == 0:
                guess_kwargs[name] = y_range * 0.5
            elif i == 1 and x_range > 0:
                guess_kwargs[name] = np.pi / x_range
            else:
                guess_kwargs[name] = 1.0
        return m.make_params(**guess_kwargs)

    m.guess = _guess
    return m
