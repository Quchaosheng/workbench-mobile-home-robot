# BSP Implementation Plan

This is the execution register for the cost-conscious robot BSP baseline.
Completion means repository artifacts and repeatable commands exist; physical
bring-up remains a separate evidence gate.

| Stage | Deliverable | Status | Exit evidence |
|---|---|---|---|
| BSP-0 | six-domain topology, ownership and CAN contract | COMPLETE | architecture docs and manifest |
| BSP-1 | Jetson board, carrier, power and thermal closure | BLOCKED | vendor schematic, load test, approved BOM |
| BSP-2 | STM32G474RET6 base and STM32G0B1 safety closure | BLOCKED | part/revision, FDCAN/pin budget, programming and safety review; legacy CH32V307 PCB ECO |
| BSP-3 | kernel config, device tree and interface enumeration | BLOCKED | BSP-1/BSP-2 inputs (carrier schematic, pinctrl/IRQ and MCU freeze) |
| BSP-4 | bootloader, rootfs, firmware bundle and recovery image | BLOCKED | BSP-3 pinned inputs and BSP-1/BSP-2 closure |
| BSP-5 | CAN discovery, six heartbeats, STOP and reset validation | NOT_EXECUTED | guarded hardware capture |
| BSP-6 | power, thermal, latency, bus-load and long-run validation | NOT_EXECUTED | calibrated raw measurements |

## Working rule

Do not close a blocked stage by changing its status manually. Attach the named
evidence first, then update this register and the release evidence register in
the same change.

BSP-3 and BSP-4 depend on BSP-1/BSP-2 closure. Until the carrier schematic,
pinctrl/IRQ resources and MCU pin budget are frozen, `bsp/image/build-inputs.yaml`
stays `inputs_unresolved` and no device-tree node or vendor digest is committed
(issue #552). Pinning those inputs is not an image build: `BSP-GATE-IMAGE`
remains below `PASS` until an image build record and boot capture exist.
