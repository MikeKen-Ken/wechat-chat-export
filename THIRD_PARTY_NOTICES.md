# Third-Party Notices

## wechatauto-replica

Repository: https://github.com/fanyuantaier/wechatauto-replica

Version: `1.3.0.10` (PyPI, exact version pin)
License: Apache License 2.0

Used for low-level access to the local Windows WeChat database.

## rust-silk

Repository: https://github.com/Wangnov/rust-silk  
Version: `v0.1.3`  
License: BSD 3-Clause

The Windows build bundles `rust-silk.exe` to convert WeChat SILK voice data to WAV.
The build downloads the pinned Windows x64 release asset and verifies its SHA-256 before packaging it.

### rust-silk / SILK license text

BSD 3-Clause License

Copyright (c) 2006-2012, Skype Limited.  
Copyright (c) 2026, wangnov.  
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice,
   this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.
3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
POSSIBILITY OF SUCH DAMAGE.

## sherpa-onnx

Repository: https://github.com/k2-fsa/sherpa-onnx  
Version used by this project: `2.0.3`  
License: Apache License 2.0

Used for optional local speech recognition.

## sv-ttk (Sun Valley ttk theme)

Repository: https://github.com/rdbende/Sun-Valley-ttk-theme  
Version used by this project: `2.6.1` (PyPI, exact version pin)  
License: MIT (Copyright (c) rdbende)

Used only for the GUI's visual theme (Windows 11 style, light/dark following Windows).

## Local ASR models (optional, user-downloaded)

Models are not bundled in the repository or downloaded silently. When the
user enables local voice transcription for the first time, the application
asks for confirmation before downloading the selected model:

1. **Qwen3-ASR 1.7B (optional external GPU runtime)**  
   https://modelscope.cn/models/Qwen/Qwen3-ASR-1.7B (Apache 2.0, runs via external PyTorch + `qwen-asr` subprocess when configured by user)
2. **Qwen3-ASR 0.6B INT8** (built-in CPU default, supports hotwords)  
   https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2  
   Verified `conv_frontend.onnx` SHA-256: `d22dc4423e0940e49884e903d2ea2f7e5567c14fc1aed97e4e26d6b8f208ef9e`  
   Verified `encoder.int8.onnx` SHA-256: `60748d3e6744a57c9c91e1b17424a6c2990567e8adceb0783940c03ed98fa9d9`  
   Verified `decoder.int8.onnx` SHA-256: `4f6885be5959ae26af3089d38ee7972c5fafbeeb1cf8d5e76eab6d8b61ca5771`
3. **FireRedASR2-AED INT8**  
   https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-fire-red-asr2-zh_en-int8-2026-02-26.tar.bz2  
   Verified `encoder.int8.onnx` SHA-256: `54048d66b6e8f3c80ea7ce95efe794587b0fd81d7271651d0decd3803852ae82`  
   Verified `decoder.int8.onnx` SHA-256: `b840ce7196ae4a14d05ae84bbf56082b6b61ccec5610fda907dddbcea37354ff`  
   Verified `tokens.txt` SHA-256: `1bc613de2112d257e61a349c3e72d1b1a9cf19c33d3ca954197ad2171e5ea07b`
4. **SenseVoice Small Int8 model**  
   https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2  
   Verified `model.int8.onnx` SHA-256: `c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51`

If a model package contains its own LICENSE / README files, the installer
keeps copies next to the installed model.

## Apache License components

This repository's `LICENSE` file contains Apache License 2.0. It is included
in the Windows ZIP package together with this file.
