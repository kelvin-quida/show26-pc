# Descriptor heap optimization for Show 26

The runtime stays in a separate AnyKyty checkout. The
[Stage 1 commit](https://github.com/kelvin-quida/AnyPS5/commit/dfa01d3cfead1da7f5eb55000ceec8b3f258bac5)
reuses descriptor pools under load. It also updates the VRAM budget test for the
new descriptor allocation defaults.

The development build used the Show 26 0.1.18 runtime source. Its
`source/build-info.json` identifies the original runtime revision as
`909db9eca716c150c5ae92bb13ef85fe31f0d2c2`. The source tarball used for
the Windows build had SHA-256
`bbf6c3ed16c9f623ad6a4cb3503f5f983d59da5d86276754304425af7fde56bc`.
The release metadata records the matching dependency revisions.

To reproduce the source tree, extract the matching `source/AnyKyty-26.tar.gz`.
Export the files at `dfa01d3cfead1da7f5eb55000ceec8b3f258bac5` from the AnyKyty fork with `git archive`
and unpack them over that source tree. The fork branch contains the changed runtime
sources and their licenses. It records the existing VGPR fix in the parent commit,
separately from the descriptor heap change.

Build the `core/libs/libs/libSceAgcDriver.prx` target in Release mode using
`docs/dev/BUILD.md` from the source archive. The local Windows x64 Release build
succeeded. The native VGPR and recompiler selection passed 9 of 11 checks.
Both multisampled-image failures reproduced in the existing baseline logs.
