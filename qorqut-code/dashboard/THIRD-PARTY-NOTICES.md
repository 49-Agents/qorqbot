# Third-party notices

The dashboard includes xterm 5.3.0 in `js/xterm.js` and `css/xterm.css`.
Both files match the corresponding files in the official npm tarball byte for
byte. These MIT-licensed assets retain their original terms and are excluded
from Qorqbot's noncommercial license terms. The additional notices embedded
in the CSS remain unchanged.

Source package: https://registry.npmjs.org/xterm/-/xterm-5.3.0.tgz

Tarball SHA-256: `1f528168b828af1e05070a2e8639e96f96c50b5b57029215aac4dbed5410ab85`

The package's license follows:

Copyright (c) 2017-2019, The xterm.js authors (https://github.com/xtermjs/xterm.js)
Copyright (c) 2014-2016, SourceLair Private Company (https://www.sourcelair.com)
Copyright (c) 2012-2013, Christopher Jeffrey (https://github.com/chjj/)

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.

---

The dashboard includes force-graph 1.52.0 in `js/vendor/force-graph.min.js`
(used by the Context graph in Ordubashy's pane). The file matches
`dist/force-graph.min.js` in the official npm tarball byte for byte. It is
MIT-licensed and excluded from Qorqbot's noncommercial license terms. The
bundle also contains its npm dependencies under their own permissive terms:
the d3 modules (d3-force-3d, d3-zoom, d3-scale and the modules they use) are
ISC; lodash-es, kapsule, @tweenjs/tween.js, bezier-js and the author's other
helper modules are MIT. Mockup: before release, list each bundled package and
its notice here.

Source package: https://registry.npmjs.org/force-graph/-/force-graph-1.52.0.tgz

Tarball SHA-256: `faf67b6b6c153a447d0c759bd78b4442cebf3894e63d5a94aa75d6d37c9ceebe`

The package's license is in `LICENSES/force-graph-MIT.txt`.

---

The dashboard includes @ricky0123/vad-web 0.0.31 in `js/vendor/vad/` (voice
activity detection for On-call's live call). `bundle.min.js`,
`bundle.min.js.LICENSE.txt`, `vad.worklet.bundle.min.js` and
`silero_vad_v5.onnx` match the files under `dist/` in the official npm tarball
byte for byte. vad-web is ISC-licensed; the model `silero_vad_v5.onnx` is the
Silero VAD model, MIT-licensed by the Silero Team. `bundle.min.js` also embeds
the JavaScript of onnxruntime-web 1.22.0 (MIT, listed below). These assets
retain their original terms and are excluded from Qorqbot's noncommercial
license terms.

Source package: https://registry.npmjs.org/@ricky0123/vad-web/-/vad-web-0.0.31.tgz

Tarball SHA-256: `d1a211cf1a2ed26297da52cc08de79e75d79838a274bfc6de546feb1f828c940`

The package carries no licence file; both licences, from the project's
repository (https://github.com/ricky0123/vad), are in
`LICENSES/vad-web-ISC.txt`.

---

The dashboard includes the WebAssembly runtime of onnxruntime-web 1.22.0 in
`js/vendor/ort/`: `ort-wasm-simd-threaded.mjs` and
`ort-wasm-simd-threaded.wasm`, run with one thread (this version ships no
separate single-threaded build). Both match the files under `dist/` in the
official npm tarball byte for byte. They are MIT-licensed by
Microsoft Corporation and excluded from Qorqbot's noncommercial license terms.
The WebAssembly binary is built with third-party libraries under their own
terms; onnxruntime's notices for them are in
`LICENSES/onnxruntime-web-ThirdPartyNotices.txt`.

Source package: https://registry.npmjs.org/onnxruntime-web/-/onnxruntime-web-1.22.0.tgz

Tarball SHA-256: `e293551f9d36d003e293d0f2937fee7b3dfdcef76d71d1449b55e2d4157c7aea`

The licence, from the same release of
https://github.com/microsoft/onnxruntime, is in
`LICENSES/onnxruntime-web-MIT.txt`.
