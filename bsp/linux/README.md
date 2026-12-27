# Linux BSP Inputs

The selected prototype target is Jetson Orin Nano Super 8GB. This directory
will hold the target kernel configuration, device-tree sources, patches and
build metadata after the carrier board is confirmed.

Required files before a physical image is called reproducible:

- `kernel-config` with the exact JetPack/L4T kernel release;
- device-tree source for power, pinctrl, CAN, UART, I2C, SPI, USB and Ethernet;
- patch manifest with upstream base and checksums;
- compiler/toolchain manifest;
- build command and output hashes.

Until the carrier schematic supplies pin and IRQ numbers, no DTS node is
allowed to claim a physical GPIO, clock, regulator or CAN controller.

## Status against issue #552

The inputs this directory must eventually pin are still open, and none of them
is fabricated to make the validator pass:

- **JetPack / L4T release and digests** — not recorded. The release choice
  cannot be frozen until the carrier board revision and power/cooling envelope
  are confirmed (`BSP-GATE-CARRIER` is `BLOCKED`), and each SHA-256 must come
  from a retrieved artifact rather than a placeholder.
- **Kernel configuration diff** — `robot_bsp.config` is the required-symbol
  prototype list. A diff against the JetPack baseline cannot be produced until
  that baseline is selected; merging this list into an unknown baseline would
  claim support that was never checked.
- **Device-tree source and pin table** — no DTS is committed. CAN, MCU UART and
  debug UART pin assignments must come from the frozen carrier schematic and
  `bsp/board-manifest.yaml` still declares `pinctrl_and_irq_numbers` unresolved.
- **Image build record and boot capture** — `BSP-GATE-IMAGE` remains
  `NOT_EXECUTED` with `evidence: NOT_ATTACHED`; pinning inputs alone must never
  promote it to `PASS`.
