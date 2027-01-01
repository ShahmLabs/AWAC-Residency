# Native Windows load pacing

The patches are for two different builds. Apply each to a clean upstream ggml-org/llama.cpp checkout with git apply. Keep the native CUDA, Vulkan, projector and server libraries matched to the original distribution.

- b13791 (fb89eb95f8936e56d5ca22241a37f5cb1075dadb) uses AWAC-loader-b13791.patch and clang-cl targeting x64 MSVC. Build the llama target as a shared library.
- b12257 (17701e48d7fa3b7dac949cb9e5e6d241a382333c) uses AWAC-loader-b12257.patch and LLVM-MinGW 18.1.8 UCRT x86_64. Compile llama-mmap.cpp with _WIN32_WINNT=0x0A00 and NTDDI_VERSION=0x0A000000 so the Windows FileStorageInfo branch supports unbuffered reads. Also apply llama/compat/001-llama-cpp-hooks.patch from ollama/ollama 9b390157f2a9807e7d6748d31aa86ceba6c01b8c. Add llama-ollama-compat.cpp and llama-ollama-compat-util.cpp to the llama target and include that compatibility directory and the llama.cpp src directory. Build libllama.dll. Omitting these hooks breaks the installed projector.

Both builds used Ninja Release, GGML_BACKEND_DL=ON, BUILD_SHARED_LIBS=ON, GGML_NATIVE=OFF and GGML_OPENMP=OFF. The 8 MiB transfer budget resets after at least 6 ms (about 1,333 MiB/s), leaving headroom for other disk traffic. The limit governs these loader paths, not other processes or later inference faults.

Verify imports and start each existing server with --version against its new dependency before rollout. Recalculate the runtime_files entry for libllama.dll in approved.json and pin that manifest in the controller launcher. For the other build, update llama.dll in runtime-qwen4-b13791/inventory.json and QWEN4_INVENTORY in production_native_factory.py, then pin the factory in the launcher. Review the paired HLV and WUD fingerprints including package and detached approval. Do not reuse prior pins for a rebuild.

| Deployed file | SHA256 |
|---|---|
| libllama.dll | 91B7BB26A2EBC29CEFA1D1B66AEC6042EF88084C5FE1B6744497FE838CE591F7 |
| llama.dll | 7B2179F81D2A6E1E98FC6DC17B3AAE03F89FAA1E93D83EC2053BC72B9789CD5A |
| approved.json | 5A2B0044247C86B9E90BDE26C014700E02AB45B7879A9C7FDA93807393294166 |
| inventory.json | 238BCDDE3650A6E32243E126B1455CA2A4D37466FCDC40D9C00F20B84C4E7910 |
| production_native_factory.py | 6F2AA4F5F894285980DFD030218A4C410A8554DC91FF92A31BFD53A1E9604669 |
| production_host_hlv.py | 07711664E7414AF3BB7F60CFAF75011E87D73944669CC5E9B1ABCEBED9DC28B7 |
| Start-AWACController.ps1 | C93F3DFE25DD0B2DC33AA0E1B349E373368B35C20E264535C6FAE98AC6002979 |
