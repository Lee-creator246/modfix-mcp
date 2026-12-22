# Third-Party Notices

`modfix-mcp`-authored code is licensed under the [MIT License](LICENSE).

Following the licensing model of `morluto/rea`, this repository strictly separates:
1. **Distributed / linked dependencies** (permissive licenses only: MIT, Apache-2.0, BSD-2/3-Clause, ISC, Zlib).
2. **Separately obtained external tools / providers** (copyleft GPL/AGPL, non-commercial, or proprietary tools) that are **never bundled or statically linked** into `modfix-mcp`. When integrated, they are invoked exclusively across process or protocol boundaries (CLI subprocess or external MCP stdio server) installed and authorized by the user.

Project and product names identify interoperability targets only and do not imply affiliation or endorsement.

---

## 1. Planned Permissive Core Dependencies (Direct / Linked)

| Component | Upstream | License | Usage in `modfix-mcp` |
| :--- | :--- | :--- | :--- |
| `tree-sitter-migoto` | `lupomikti/tree-sitter-migoto` | MIT | Native Rust/C binding for lossless 3DMigoto/XXMI INI CST parsing (never compiled to WASM). |
| `Anime-Game-Remap` (`AGRemap`) | `nhok0169/Anime-Game-Remap` | Apache-2.0 | CFG INI analysis & binary Vertex Group (`Blend.buf`) remapping API. |
| `rusty_dds` / `bcn-decode` | `Remade-With-Rust/rusty_dds`, `patodois/bcn-decode` | MIT / Apache-2.0 | Cross-platform DDS container + BC1–BC7/BC6H validation & encoding. |
| `DirectXTex` (`texconv`/`texdiag`) | `microsoft/DirectXTex` | MIT | Windows gold-standard DDS diagnostics & BC7 conversion. |
| `d3dasm` / `dx` | `coconutbird/d3dasm`, `Kalmarv/dx` | Permissive (verify crate version on pin) | Offline DXBC (SM4/5) & DXIL (SM6) container/RDEF/SSA-IR inspection. |
| `meshoptimizer` | `zeux/meshoptimizer` | MIT | Non-Blender index/mesh optimization & LOD utilities. |
| `NVlabs/flip` (`flip-evaluator`) | `NVlabs/flip` | BSD-3-Clause | Perceptual LDR/HDR-FLIP visual regression diff (P2). |
| `ModDeck` / `Endfield-Mod-Repair` rules | `yuzhoujun/ModDeck`, `WuDunYaKuSya/Endfield-Mod-Repair` | MIT | Inspiration & declarative static audit rules. |
| `CUE4Parse` / `UAssetAPI` | `FabianFG/CUE4Parse`, `atenfyr/UAssetAPI` | Apache-2.0 / MIT | Future cross-engine Unreal Engine asset inspection/patching (P2). |

---

## 2. Separately Obtained External Providers (NEVER Bundled / NEVER Linked)

Users install and configure these external tools independently; `modfix-mcp` only speaks to them via subprocess or MCP protocol if explicitly enabled:

| External Tool | Upstream | License / Boundary | Isolation Rule |
| :--- | :--- | :--- | :--- |
| `XXMI-Launcher` / `XXMI-Libs-Package` | `SpectrumQT/*` | GPL-3.0 | External runtime/loader; read-only config/log inspection only. |
| `ProjectBunny` DX11/DX12 MCP | `StarBobis/ProjectBunny` | GPL-3.0 | External stdio MCP provider (user-installed). |
| `Wuwa_Mod_Fixer` (`wuwa-mod-cli`) | `Moonholder/Wuwa_Mod_Fixer` | GPL-3.0 | External CLI subprocess only. |
| `WuWa_MOD_WojuFixer` | `Woju25/WuWa_MOD_WojuFixer` | AGPL-3.0 | External only; never linked or redistributed. |
| `Nahida Desktop` / `XXMM` / `3dmigoto-merger` | Various | GPL-3.0 | Host managers respected via metadata whitelists. |
| `Petrascyll/*` / `Gi-FaceFix` | Various | CC BY-NC-ND 4.0 | **Prohibited from modification or redistribution.** |
| `d3dxSkinManage-Plus` | `CHN-HelloWorld/d3dxSkinManage-Plus` | PolyForm Noncommercial | Host manager respected only; never bundled. |
| `fxc.exe` / `pixtool.exe` | Microsoft Windows SDK / PIX | Proprietary | User-installed external Windows CLI only. |

---

## 3. Security & DRM Policy

- `modfix-mcp` **never** auto-downloads or executes unverified third-party `.exe` fixers. All community fix rules ingested by the engine must be declarative, checksum-verified JSON recipes.
- Mods protected by machine-locking, watermarking encryption, password-protected archives, or custom closed-source `d3d11.dll` loaders are classified as `unsupported_drm_protected` and immediately skipped without attempting circumvention.
