# Runtime optimizations for Show 26 0.1.18

- [P0.1 – Descriptor heap](p0.1-descriptor-heap.patch) grows descriptor
  pools, reuses completed pools and updates the VRAM budget test.
- [P0.2 – Vulkan queue submissions](p0.2-vulkan-submissions.patch) coalesces
  submissions, adjusts idle flush thresholds and adds tests for idle flushes
  and cross-queue label ordering.

Both patches apply independently to the Show 26 0.1.18 runtime source.
The release's `source/build-info.json` identifies the runtime revision as
`909db9eca716c150c5ae92bb13ef85fe31f0d2c2`. The
`source/AnyKyty-26.tar.gz` used for verification has SHA-256
`bbf6c3ed16c9f623ad6a4cb3503f5f983d59da5d86276754304425af7fde56bc`.

Extract the source archive into a separate directory. From the extracted
`AnyKyty-26` directory, use Git Bash and replace `/path/to/show26-pc` with
the project checkout:

```bash
patches=/path/to/show26-pc/anykyty/source
git apply --check "$patches/p0.1-descriptor-heap.patch"
git apply "$patches/p0.1-descriptor-heap.patch"
git apply --check "$patches/p0.2-vulkan-submissions.patch"
git apply "$patches/p0.2-vulkan-submissions.patch"
```

Build the `core/libs/libs/libSceAgcDriver.prx` target using
`docs/dev/BUILD.md` from the source archive. The patches cover the descriptor
heap and queue-submission changes. The separately developed VGPR change is
outside this patch series.
