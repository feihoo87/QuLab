"""Public convenience imports. Loading QuLab itself requires no scientific runtime."""

from importlib import import_module as _import_module

from . import version

__version__ = version.__version__


_EXPORTS = {
    "qlisp": (
        "CR",
        "CX",
        "CZ",
        "SWAP",
        "A",
        "B",
        "BellPhiM",
        "BellPhiP",
        "BellPsiM",
        "BellPsiP",
        "H",
        "S",
        "Sdag",
        "SQiSWAP",
        "T",
        "Tdag",
        "U",
        "Unitary2Angles",
        "applySeq",
        "fSim",
        "iSWAP",
        "kak_decomposition",
        "kak_vector",
        "make_immutable",
        "measure",
        "phiminus",
        "phiplus",
        "psiminus",
        "psiplus",
        "regesterGateMatrix",
        "rfUnitary",
        "seq2mat",
        "sigmaI",
        "sigmaM",
        "sigmaP",
        "sigmaX",
        "sigmaY",
        "sigmaZ",
        "synchronize_global_phase",
    ),
    "qlispc": (
        "COMMAND",
        "FREE",
        "NOTSET",
        "PUSH",
        "READ",
        "SYNC",
        "TRIG",
        "WRITE",
        "compile",
        "get_arch",
        "libraries",
        "mapping_qubits",
        "register_arch",
    ),
    "qlispc.kernel_utils": ("qcompile",),
    "wath": (
        "Interval",
        "Primes",
        "Transmon",
        "Z2probs",
        "complex_amp_to_real",
        "effective_temperature",
        "exception",
        "find_axis_of_symmetry",
        "find_center_of_symmetry",
        "find_cross_point",
        "fit_circle",
        "fit_cosine",
        "fit_k",
        "fit_max",
        "fit_peaks",
        "fit_pole",
        "getFTMatrix",
        "graph",
        "inv_poly",
        "lin_fit",
        "point_in_ellipse",
        "point_in_polygon",
        "point_on_ellipse",
        "point_on_segment",
        "poly_fit",
        "probs2Z",
        "relative_delay_to_absolute",
        "thermal_excitation",
        "viterbi_hmm",
    ),
    "waveforms": (
        "D",
        "chirp",
        "const",
        "cos",
        "cosh",
        "coshPulse",
        "cosPulse",
        "cut",
        "drag",
        "drag_sin",
        "drag_sinx",
        "exp",
        "function",
        "gaussian",
        "general_cosine",
        "hanning",
        "interp",
        "mixing",
        "one",
        "poly",
        "registerBaseFunc",
        "registerDerivative",
        "samplingPoints",
        "sign",
        "sin",
        "sinc",
        "sinh",
        "square",
        "step",
        "t",
        "wave_eval",
        "zero",
    ),
    ".visualization": (
        "autoplot",
        "plot_mat",
    ),
    ".visualization.plot_layout": ("fill_layout",),
}
_NAMES = {name: (path, name) for path, names in _EXPORTS.items() for name in names}
_NAMES.update(
    {
        "draw_qlisp": ("qlisp", "draw"),
        "draw_layout": (".visualization.plot_layout", "draw"),
    }
)
_SUBMODULES = {"device", "visualization", "cli", "experiment", "storage"}
__all__ = list(_NAMES)


def __getattr__(name):
    if name in _NAMES:
        path, symbol = _NAMES[name]
        value = getattr(_import_module(path, __name__), symbol)
    elif name in _SUBMODULES:
        value = _import_module(f".{name}", __name__)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | _SUBMODULES | set(__all__))
