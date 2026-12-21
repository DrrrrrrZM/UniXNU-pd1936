# PD1936 Data 种子增长交接包（macOS / GitHub Actions）

## 背景（要解决什么）

PD1936（SM8150，iPadOS 17.7.11）的 Data 是 payload 里的 128 MiB `scratch-data.img`（DBRDISK1 打包的 APFS 种子，逻辑盘 134,217,728 B，卷 UUID `171d2590-2a34-44c4-a170-9c77a5e777d2`）。

- 128 MiB 不够：真机 uptime≈305 s 起 APFS **ENOSPC** 风暴（launchd/bluetoothd/osanalyticshelper…）。
- 我们自己手搓的 512 MiB grow（改 NXSB block_count、spaceman、CIB、chunk bitmap）有问题：px53 屏上诊断
  `PD1936-RB: start OK, bytes=536870912, sparse=1, res=1036288, matches=0`；
  iomedia 里只有 `AppleAPFSMedia disk5 uuid=564E4057-…`（**容器**媒体），**没有带卷 UUID `171D2590-…` 的 `AppleAPFSVolume` 媒体** → `selectVolumeSeed` 找不到卷 → `offline scratch Data mount failed: 2`。

官方正规做法（`UniXNU/scripts/seed-data-grow.py`）：用 macOS 的 `diskutil apfs resizeContainer` 做真正的 APFS 增长，再 `packed_ramdisk.pack` 重新打 DBRDISK1。这个脚本依赖 macOS 的 `hdiutil` / `diskutil`，我们的 Linux(WSL) 跑不了 → 请你在 Mac（或 GitHub Actions 的 macOS runner）上跑。

## 包里有什么

| 路径 | 说明 |
|---|---|
| `input/base.dbr` | **原始 128 MiB 种子**打成的 DBRDISK1（1,048,720 B，sha256 `0544e4f3ef379a6a3a54f13da63df6fbdc252667485efa220a6e71ca3a687503`）；logical 134,217,728 B；NXSB block_count 32758；容器 UUID `564e4057-a522-43d8-8112-9ac2e5422378`；卷 UUID `171d2590-2a34-44c4-a170-9c77a5e777d2` |
| `scripts/seed-data-grow.py` | 官方脚本（原样，取自 UniXNU `scripts/`） |
| `drivers/DarwinBoot/Test/packed_ramdisk.py` | 官方 DBRDISK1 打包/解析模块（`seed-data-grow.py` 依赖，目录布局保持原样） |
| `check_grown.py` | 输出自检（macOS/Linux 都能跑，纯 Python） |
| `grow.sh` | macOS 一键：`bash grow.sh 3` |
| `github-workflow-grow-pd1936-data.yml` | 可选：GitHub Actions 工作流（见下） |
| `SHA256SUMS` | 包内文件校验 |

## macOS 上怎么做（推荐）

前置：macOS + Xcode Command Line Tools（`python3`、`hdiutil`、`diskutil` 都在）；不需要 sudo。**不要挂载种子镜像**（脚本自己 `hdiutil attach -nomount`）。

```bash
cd pd1936-data-grow-handover
bash grow.sh 3
# 等价于：
# python3 scripts/seed-data-grow.py --gib 3 input/base.dbr out/data-3g.dbr
# python3 check_grown.py out/data-3g.dbr --gib 3
# shasum -a 256 out/data-3g.dbr
```

- `--gib` 只接受 **3..1024** 的整数（脚本限制；我们建议 **3**，最小就够：3 GiB 对 128 MiB 的原内容绰绰有余；packed 只存非零页，文件大小约 1 MB 级别，payload 放得下）。
- 成功标志：`check_grown.py` 打印 **`RESULT: PASS`**，并生成 `out/data-3g.dbr`。
  - 自检内容：DBRDISK1 可解析；logical = 3 GiB；NXSB block_size 4096；容器大小落在 logical 内（差 0..64 MiB）；**容器 UUID 不变** `564e4057-a522-43d8-8112-9ac2e5422378`；某个 APSB 里有**卷 UUID 不变** `171d2590-2a34-44c4-a170-9c77a5e777d2`。
- **把 `out/data-3g.dbr` 发回给我**（连同 `shasum -a 256` 的输出与文件大小）即可。若 `diskutil`/`hdiutil` 报错，把终端输出原文贴回。

> 不要用 `make-data-seed.py` 重新造一个新 seed（那会换 UUID，内核里 `XNU_OWNER_DATA_VOLUME_UUID` 对不上）；必须从 `input/base.dbr` 用 `seed-data-grow.py` 增长。

## GitHub Actions 能不能干？——能

GitHub-hosted 的 **macOS runner**（`macos-14` / `macos-15`）是真实 macOS，自带 `hdiutil`、`diskutil`、`python3`，可以跑 `seed-data-grow.py`。

做法（已有现成分支 `handover/data-grow` @ `DrrrrrrZM/UniXNU-pd1936` 可参考）：
1. 新建一个 GitHub 仓库（public/private 都行），把**本包根目录的全部内容**（含 `input/base.dbr`、`scripts/`、`drivers/`、`check_grown.py`）push 进去。
2. 把 `github-workflow-grow-pd1936-data.yml` 复制为 `.github/workflows/grow-pd1936-data.yml` 并 push。
   - 该 workflow 已含 **`on: push: branches: [handover/data-grow]`**：推到名为 `handover/data-grow` 的分支就自动跑（`workflow_dispatch` 按钮只在 workflow 位于默认分支时才出现，所以别只靠手动按钮）。
3. 跑完（约几分钟）进入 **Actions** 里这次 run → 页面底部 **Artifacts** → 下载 `pd1936-data-3g`（zip 里是 `data-3g.dbr`），发回给我。

注意事项：
- public 仓库 Actions 免费；**private 仓库 macOS runner 按 10× 计分钟**（免费额度 2000 分钟/月 → macOS 约 200 分钟）。
- 日志里会打印 `sw_vers`、`which hdiutil diskutil`、`check_grown` 的 `RESULT: PASS` 与 `shasum -a 256`；若 `diskutil apfs resizeContainer` 在 runner 上报错，把该 run 的日志贴回。
- workflow 里已含 `actions/upload-artifact@v4`（`if-no-files-found: error`），所以只有 `data-3g.dbr` 真生成且 check 通过才会出 artifact。

## 拿到之后我们这边做

把 `data-3g.dbr` 作为 payload 的 `scratch-data.img`（cx52 起 `[payload.adt] packed_data_ramdisk = true` 已是这个形态），重新 pack 出镜像 → 刷 → 看：
- `PD1936-RB fallback…` 不再出现；`selectVolumeSeed` 能按卷 UUID `171D2590…` 找到卷（disk5s1）；
- `spaceman … smfree` 显示 3 GiB 级的空闲块；**ENOSPC 消失**；
- swap/transfer 是否超过 4 帧、`FRAME`、SpringBoard 是否继续。

包内校验见 `SHA256SUMS`。

---

## 更新（2026-12-21，cx55）：请用 `input/base-fixed.dbr`

第一次在 GitHub Actions `macos-26` 上跑官方 `seed-data-grow.py` 时，macOS 的 APFS 校验拒绝了原 `input/base.dbr`：

```
error: extended attribute (id 252): invalid key length (31), given name_len (20)
fsroot tree is invalid
The volume /dev/rdisk8s1 with UUID 171D2590-2A34-44C4-A170-9C77A5E777D2 was found to be corrupt and cannot be repaired
Error: -69716: Storage system verify or repair failed
```

原因：原种子 fsroot 树里 `com.apple.fs.symlink` 那条 xattr 键多带了一个 NUL 被算进 key length（31，应为 30）。
`input/base-fixed.dbr` 是修好后的种子（sha256 `5a23c90e12f66de607883b4e899a4ce34b86f55b9952ed17ab5e21d7867e37a2`，1,048,720 B；逻辑 sha256 `71cdea7c158e207b5538a9ea304ef7ca94a19f59f72ecae93f2cc576c97a1cf7`；logical 134,217,728 B；容器 UUID / 卷 UUID / block_count 不变）。**workflow 和 `grow.sh` 已经改用 `input/base-fixed.dbr`**；`input/base.dbr` 是修复前原件，仅留对照。

## 再更新（2026-12-21，cx56 rev2）：请用 `input/base-fixed2.dbr`

`base-fixed.dbr`（cx55）把 xattr 键的尾部 NUL 去掉、klen 31→30 后，macOS fsck 改报：
`error: extended attribute (id 252): invalid name (com.apple.fs.symlink), given name_len (20)`。
按 Apple APFS Reference（`j_xattr_key_t.name_len` = 名字长度**含结尾 NUL**）与 apfsprogs `read_xattr_key`（`strlen(name)+1 == namelen`）：正确修法是 **name_len 20→21（把 NUL 计入），key length 保持 31**。
`input/base-fixed2.dbr`（sha256 `9bb92f9d0267d4740102d8d4561cc2e4595bcc07ee00833b272d788766af7ab7`，1,048,720 B；逻辑 sha256 `836317142ce25ccb5623e43ed6281613796de866bf7926cd45d4de0a31e61161`）从原始种子出发只改 block 30013 的 name_len u16（20→21）+ 重算 Fletcher64。
**workflow 与 `grow.sh` 已改用 `input/base-fixed2.dbr`**；`base.dbr`、`base-fixed.dbr` 仅留作对照。
