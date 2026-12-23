# QuLab
[![Test and publish](https://github.com/feihoo87/QuLab/actions/workflows/workflow.yml/badge.svg)](https://github.com/feihoo87/QuLab/actions/workflows/workflow.yml)
[![Coverage Status](https://coveralls.io/repos/github/feihoo87/QuLab/badge.svg)](https://coveralls.io/github/feihoo87/QuLab)
[![Updates](https://pyup.io/repos/github/feihoo87/QuLab/shield.svg)](https://pyup.io/repos/github/feihoo87/QuLab/)
[![Docs Status](https://readthedocs.org/projects/qulab/badge/?version=latest)](http://qulab.readthedocs.org)
[![PyPI version](https://badge.fury.io/py/QuLab.svg)](https://badge.fury.io/py/QuLab)
[![](https://img.shields.io/badge/python-3.10%2B-brightgreen.svg)]()
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.3352232.svg)](https://doi.org/10.5281/zenodo.3352232)

**Documentation can be found at [qulab.readthedocs.org](https://qulab.readthedocs.org/).**

## Installation
We encourage installing QuLab via the pip tool (a python package manager):
```bash
python -m pip install QuLab
```

To install from the latest source, you need to clone the GitHub repository on your machine.
```bash
git clone https://github.com/feihoo87/QuLab.git
```

Then dependencies and QuLab can be installed in this way:
```bash
cd QuLab
python -m pip install -e .
```

## Usage

Start with `qulab --help` for interactive use or `qulab schema` for automation.
In a source checkout, use `uv run qulab`. These examples work offline without an archive.

```bash
qulab schema
qulab schema runs.preview
qulab call sim.describe --input '{"kind":"t1_probe.v1"}'
qulab schema device.status
```

`qulab call NAME --input -` reads a JSON object from stdin and returns one versioned
JSON response on stdout. See the [CLI guide](docs/cli/index.rst) for a complete
simulation, run search, bounded previews, exports and error handling.

For asynchronous execution, start with `qulab schema tasks.submit`.
Use the returned `run_id` with `tasks.show`, `tasks.wait`, `tasks.cancel` and
`runs.preview`. The [task guide](docs/experiment/tasks.rst) covers offline
simulation and operator-approved plans for supervised devices.

## Device services

On an instrument host, install the standalone runtime with
`python -m pip install qurpc`. Chassis providers and drivers are separate distributions.
The NS, virtual and VISA implementations live in the autolab project under
`autolab_runtime/device_drivers` (`autolab-drivers`). A remote controller only
needs QuLab. See the [service guide](docs/device/index.rst).

```bash
qurpc check --config chassis.toml
qurpc serve --config chassis.toml
# In another terminal on the controller
qulab device status --config client.toml --json
qulab device inspect --config client.toml --json
```

## QuLab 3.1

Device scans zero omitted waveform channels before acquisition and clear all
writable waveforms before returning the device reservation. For NS systems,
install qurpc 3.1 on both ends and autolab-drivers 0.3 on each chassis.
Controllers can pass real waveforms directly or freeze a fixed pulse once with
`qulab.device.WaveformBlock.capture(pulse)`. See the [device guide](docs/device/index.rst)
for sampling, caching, and recovery.

## Upgrading to QuLab 3.0

The [device API](docs/device/index.rst) is provided by [qurpc 3.x](https://github.com/feihoo87/qurpc).
`qulab.device` re-exports the same classes for controller code. Install matching versions on all chassis.
Import NS drivers from `autolab_drivers.ns` and `virtual_manager` from
`autolab_drivers.virtual`. The short names `create_device("Virtual")` and
`create_device("FakeInstrument")` work with the driver package installed. Both use `Driver` and `Quantity`,
as does `autolab_drivers.visa.VisaDevice`. Replace `BaseDevice` decorators with quantity declarations
and use `read`, `write` and `trigger` on an open driver. For synthetic traces,
import `FakeInstrument` from `autolab_drivers.virtual`.

`qulab.executor`, `qulab.scan` and `qulab.sys` have been
removed along with their root exports and CLI commands. Use `qulab tasks` for
scheduling, `qulab runs` for archived experiments and `qulab storage server` for
remote storage. Legacy scan record IDs have no mapping to run or dataset IDs.

## Running Tests
To run tests:

```
uv run python -m pytest tests
```

## Attribution
If you make use of this code, please consider citing the Zenodo DOI [![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.3352232.svg)](https://doi.org/10.5281/zenodo.3352232) as a software citation:
```
@misc{xu_huikai_2019_3352232,
  author       = {Xu, Huikai},
  title        = {QuLab},
  month        = aug,
  year         = 2019,
  doi          = {10.5281/zenodo.3352232},
  url          = {https://doi.org/10.5281/zenodo.3352232}
}
```

## Reporting Issues
Please report all issues [on github](https://github.com/feihoo87/QuLab/issues).

## License

[MIT](https://opensource.org/licenses/MIT)
