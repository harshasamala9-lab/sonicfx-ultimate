# License inventory (runtime + build)

SonicFX Ultimate itself: **MIT** (`LICENSE`).

Linux runtime dependencies are obtained from Ubuntu repository packages (no
pushing/patching of third-party artefacts into the system audio config).
Windows obtains Python and Equalizer APO from their official installers; no
third-party binary is bundled in this repository.

| Component | License | Why/runtime role | Package / source |
|---|---|---|---|
| PipeWire 1.6.2 | MIT/LGPL-2.1 | real-time graph + hosting of DSP plugins in audio thread | `pipewire`, `pipewire-pulse`, `wireplumber` |
| libpipewire-module-filter-chain | MIT (part of PipeWire) | the C DSP chains we generate configs/host | `pipewire` |
| SWH plugins (Steve Harris LADSPA) | GPL-2.0+ | stereo widening (`matrixSpatialiser`), look-ahead limiter for Virtual Cinema, Dyson compressor | `swh-plugins` |
| libmysofa / MIT KEMAR SOFA | BSD-3-Clause (library) + MIT KEMAR dataset terms | native SOFA HRTF reader and measured binaural dataset; also used by the local derived headphone monitor for Black Meridian | `libmysofa1` |
| Calf Studio Gear (LV2/LADSPA) | LGPL-2.1+ | compressor, look-ahead limiter, reverb, multiband, gate, de-esser | `calf-plugins` |
| Zam-plugins (LV2) | GPL-3.0+ | ZaMaximX2/comp limiter, gate (fallbacks) | `zam-plugins` |
| Bauer bs2b LADSPA | GPL-2.0+ & MIT | headphone crossfeed algorithm | `bs2b-ladspa` |
| amb-plugins | GPL-2.0+ | ambisonic helper experiments (optional) | `amb-plugins` |
| pulseaudio-utils (`parec`, `pactl`) | LGPL-2.1+ | output-monitor capture for the Peak meter and Wave Studio; diagnostics convenience | `pulseaudio-utils` |
| Equalizer APO 1.4.2 | GPL-2.0 | Windows real-time APO/DSP backend (separate native process) | official SourceForge installer |
| uv | MIT or Apache-2.0 | dependency lock, environment setup and developer tooling | Astral (`uv`) |
| soundcard | BSD-3-Clause | optional WASAPI loopback peak meter on Windows | PyPI (`soundcard`) |
| PySide6 6.12 | LGPL-3.0 | Qt6 desktop GUI bindings | PyPI (`PySide6`) |
| NumPy | BSD-3-Clause | offline design/validation math (not audio path) | PyPI |
| SciPy | MIT(mostly) | offline designs / test reference math | PyPI |
| pytest (+pytest-qt etc.) | MIT | test tooling only | PyPI |
| Python | PSF-2.0 | application VM | `python3` / python.org installer |
| VSCO 2 Community Edition (sampled instruments used to render Black Meridian) | CC0 1.0 | orchestral brass, strings, percussion and metals; source revision pinned in `soundtrack/instruments.py` | `sgossner/VSCO-2-CE` (samples fetched only when rebuilding the score) |
| Sonatina Symphonic Orchestra chorus (used to render Black Meridian) | CC Sampling Plus 1.0 | male/female chorus samples; source revision pinned in `soundtrack/instruments.py` | `peastman/sso` (samples fetched only when rebuilding the score) |
| EBU ADM Renderer (`ear`) 2.1.0 | BSD-3-Clause-Clear | optional offline reference renderer used to produce the 7.1.4 print from ADM; not bundled or used at runtime | separately installed in a Python 3.11 environment |
| RNNoise (optional opt-in build) | BSD-3-Clause | FCC/DOR metadata? — training set (speech model levels), optional | source build (see limits doc) |

Notes:

* There is no bundling of *proprietary* DSP code; no Dolby software or branding.
* Because running processes host GPL-2.0+ LADSPA plugins in the same address
  space (PipeWire process), mixing is treated as a link event; we do not copy
  plugin sources into this project and simply document the freestanding
  dependency chain, as allowed for normal apt-installed components.
* Equalizer APO is a separate GPL-2.0 program installed by the user. SonicFX
  talks to it only by writing its documented configuration file; it is not
  linked into the SonicFX Python process.
* Wheels are fetched at install time. uv can reuse its local cache. The
  application has **no mandatory network access at runtime**.
* The two `Black-Meridian` WAV deliverables are rendered audio made with
  transformed VSCO 2 CE (CC0 1.0) and Sonatina Symphonic Orchestra chorus
  (CC Sampling Plus 1.0) samples plus original procedural synthesis. They do
  not bundle the source sample libraries. Attribution, pinned source revisions
  and the optional build-time EBU ADM Renderer are documented in
  [`soundtrack/README.md`](../soundtrack/README.md).
