"""基于 lmfit 的内置模型。

每个 create_* 函数返回预配置的 lmfit.Model，包含：
- 物理直观的参数定义（如峰值高度而非面积）
- 合适的 guess() 方法（利用数据特征猜测初值）
- 物理约束的参数边界
"""

from __future__ import annotations

import numpy as np
import lmfit


# ---------------------------------------------------------------------------
# Helper: peak detection and FFT-based guess
# ---------------------------------------------------------------------------

def _guess_from_peak(
    data: np.ndarray,
    x: np.ndarray,
    negative: bool = False,
) -> tuple[float, float, float, float]:
    """从数据中猜测峰值参数。

    Returns:
        (amplitude, center, sigma, offset) — 均为标量
    """
    offset = np.min(data) if not negative else np.max(data)
    amplitude = np.max(data) - np.min(data)
    if negative:
        amplitude = np.min(data) - np.max(data)
    center = x[np.argmax(data)] if not negative else x[np.argmin(data)]

    half_max = offset + amplitude / 2
    above_half = data >= half_max if not negative else data <= half_max
    idx = np.where(above_half)[0]
    if len(idx) >= 2:
        fwhm = abs(x[idx[-1]] - x[idx[0]])
        sigma = fwhm / (2 * np.sqrt(2 * np.log(2)))
    else:
        sigma = (np.max(x) - np.min(x)) / 6
    sigma = max(sigma, 1e-8)
    return amplitude, center, sigma, offset


def _guess_from_fft(
    data: np.ndarray,
    x: np.ndarray,
) -> tuple[float, float, float, float]:
    """通过 FFT 猜测正弦参数。

    Returns:
        (amplitude, frequency, phase, offset)
    """
    offset = np.mean(data)
    y = data - offset
    n_fft = max(1024, len(y) * 4)
    yf = np.fft.rfft(y, n=n_fft)
    freqs = np.fft.rfftfreq(n_fft, d=(x[1] - x[0]) if len(x) > 1 else 1.0)

    # 跳过 DC 分量
    if len(freqs) > 1 and len(yf) > 1:
        peak_idx = np.argmax(np.abs(yf[1:])) + 1
        frequency = freqs[peak_idx]
        phase = np.angle(yf[peak_idx])
    else:
        frequency = 1.0
        phase = 0.0
    frequency = max(frequency, 1e-8)
    amplitude = (np.max(y) - np.min(y)) / 2
    return amplitude, frequency, phase, offset


# ---------------------------------------------------------------------------
# Model factories
# ---------------------------------------------------------------------------

def create_linear_model() -> lmfit.Model:
    """线性模型 y = slope * x + intercept。"""
    return lmfit.models.LinearModel()


def create_quadratic_model() -> lmfit.Model:
    """二次模型 y = a*x^2 + b*x + c。"""
    return lmfit.models.QuadraticModel()


def create_gaussian_model() -> lmfit.Model:
    """高斯模型 y = amplitude * exp(-(x-center)^2/(2*sigma^2)) + offset。

    amplitude 是峰值高度（非面积），offset 是基线偏移。
    """
    def _gaussian(x, amplitude, center, sigma, offset):
        return amplitude * np.exp(-((x - center) ** 2) / (2 * sigma**2)) + offset

    m = lmfit.Model(_gaussian, independent_vars=['x'])
    m.set_param_hint('amplitude', min=0)
    m.set_param_hint('sigma', min=0)

    def _guess(data, x, **_):
        amp, cen, sig, off = _guess_from_peak(data, x)
        return m.make_params(amplitude=amp, center=cen, sigma=sig, offset=off)

    m.guess = _guess
    return m


def create_lorentzian_model() -> lmfit.Model:
    """洛伦兹模型 y = amplitude/(1 + ((x-center)/gamma)^2) + offset。

    amplitude 是峰值高度，gamma 是半宽（HWHM），offset 是基线偏移。
    """
    def _lorentzian(x, amplitude, center, gamma, offset):
        return amplitude / (1 + ((x - center) / max(gamma, 1e-10))**2) + offset

    m = lmfit.Model(_lorentzian, independent_vars=['x'])
    m.set_param_hint('amplitude', min=0)
    m.set_param_hint('gamma', min=0)

    def _guess(data, x, **_):
        amp, cen, sig, off = _guess_from_peak(data, x)
        # 洛伦兹半宽 gamma = FWHM/2 = sigma * sqrt(2*ln(2))
        gamma = sig * np.sqrt(2 * np.log(2))
        return m.make_params(amplitude=amp, center=cen, gamma=gamma, offset=off)

    m.guess = _guess
    return m


def create_exponential_model() -> lmfit.Model:
    """指数衰减模型 y = amplitude * exp(-x / decay) + offset。

    decay > 0 表示衰减，offset 是基线偏移。
    """
    def _exponential(x, amplitude, decay, offset):
        return amplitude * np.exp(-x / max(decay, 1e-10)) + offset

    m = lmfit.Model(_exponential, independent_vars=['x'])
    m.set_param_hint('amplitude', min=0)
    m.set_param_hint('decay', min=0)

    def _guess(data, x, **_):
        offset = np.min(data)
        y = np.maximum(data - offset, 1e-10)
        coeffs = np.polyfit(x, np.log(y), 1)
        amplitude = np.exp(coeffs[1])
        # decay = -1/slope（指数衰减的斜率是负的）
        decay = -1.0 / coeffs[0] if coeffs[0] < 0 else (np.max(x) - np.min(x)) / 2
        return m.make_params(amplitude=amplitude, decay=decay, offset=offset)

    m.guess = _guess
    return m


def create_sine_model() -> lmfit.Model:
    """正弦模型 y = amplitude * sin(2*pi*frequency*x + phase) + offset。"""
    def _sine(x, amplitude, frequency, phase, offset):
        return amplitude * np.sin(2 * np.pi * frequency * x + phase) + offset

    m = lmfit.Model(_sine, independent_vars=['x'])
    m.set_param_hint('amplitude', min=0)
    m.set_param_hint('frequency', min=0)
    m.set_param_hint('phase', min=-np.pi, max=np.pi)

    def _guess(data, x, **_):
        amp, freq, phi, off = _guess_from_fft(data, x)
        return m.make_params(
            amplitude=amp, frequency=freq, phase=phi, offset=off
        )

    m.guess = _guess
    return m


def create_cos_decay_model() -> lmfit.Model:
    """阻尼余弦模型 y = amplitude * exp(-x/tau) * cos(2*pi*f*x + phi) + offset。

    用于 T2 Ramsey 等实验。
    """
    def _damped_cos(x, amplitude, decay, frequency, phase, offset):
        return (amplitude * np.exp(-x / max(decay, 1e-10)) *
                np.cos(2 * np.pi * frequency * x + phase) + offset)

    m = lmfit.Model(_damped_cos, independent_vars=['x'])
    m.set_param_hint('amplitude', min=0)
    m.set_param_hint('decay', min=0)
    m.set_param_hint('frequency', min=0)
    m.set_param_hint('phase', min=-np.pi, max=np.pi)

    def _guess(data, x, **_):
        offset = np.mean(data)
        y = data - offset
        _, frequency, phase, _ = _guess_from_fft(y, x)
        amplitude = np.max(np.abs(y))
        abs_y = np.abs(y)
        peak_idx = np.argmax(abs_y)
        decay_idx = np.where(abs_y[peak_idx:] < amplitude / np.e)[0]
        if len(decay_idx) > 0:
            tau = x[peak_idx + decay_idx[0]] - x[peak_idx]
        else:
            tau = (np.max(x) - np.min(x)) / 2
        tau = max(tau, (x[1] - x[0]) * 2) if len(x) > 1 else 1.0
        return m.make_params(
            amplitude=amplitude, decay=tau,
            frequency=frequency, phase=phase, offset=offset,
        )

    m.guess = _guess
    return m


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

BUILTIN_MODELS: dict[str, callable] = {
    'linear': create_linear_model,
    'quadratic': create_quadratic_model,
    'gaussian': create_gaussian_model,
    'lorentzian': create_lorentzian_model,
    'exponential': create_exponential_model,
    'sine': create_sine_model,
    'cos_decay': create_cos_decay_model,
}

LinearModel = create_linear_model  # pylint: disable=invalid-name
QuadraticModel = create_quadratic_model  # pylint: disable=invalid-name
GaussianModel = create_gaussian_model  # pylint: disable=invalid-name
LorentzianModel = create_lorentzian_model  # pylint: disable=invalid-name
ExponentialModel = create_exponential_model  # pylint: disable=invalid-name
SineModel = create_sine_model  # pylint: disable=invalid-name
CosDecayModel = create_cos_decay_model  # pylint: disable=invalid-name


def get_model(name: str) -> lmfit.Model:
    """根据名称获取内置模型。"""
    if name not in BUILTIN_MODELS:
        available = ', '.join(BUILTIN_MODELS.keys())
        raise KeyError(f"未知模型 '{name}'，可用模型: {available}")
    return BUILTIN_MODELS[name]()


def list_models() -> list[str]:
    """列出所有已注册的内置模型名称。"""
    return list(BUILTIN_MODELS.keys())
