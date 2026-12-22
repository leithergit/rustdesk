# 低带宽分支的自动合并

`lowbw-automerge.yml` 每天跑一次（也可在 Actions 页面手动运行）：

1. 查官方 rustdesk/rustdesk 最新的版本标签（x.y.z）。
2. 若 fork 上还没有 `lowbw-<标签>` 分支，就把最新 lowbw 分支上的提交（除 `CI:` 提交外）逐个 cherry-pick 到新标签上。
3. 用 `gen_build_workflow.py` 从新标签的 `flutter-build.yml` 重新生成 `lowbw-build.yml`，作为最后一个 `CI:` 提交。
4. 推送 `lowbw-<标签>` 分支，推送会自动触发 Windows x64、macOS arm64、Ubuntu 编译（未签名，产物在该次运行的 Artifacts 里）。
   编完后自动在本仓库 Releases 页发布 `lowbw-<版本>` 预发布，附上安装包和中英文安装说明（含 macOS 第一次打开的步骤）。同一版本重新编译时会替换旧的发布。
5. 有冲突就什么都不推，在本仓库开一个 issue，写明冲突文件和手工处理的命令。

只推分支，不推版本号标签（`1.5.6` 这类标签会触发官方的发布流程）。发布用的标签是 `lowbw-<版本>`，由编译流程用自带 token 创建，不会触发任何流程。

## 一次性设置

- 仓库 Secret `LOWBW_PUSH_TOKEN`：fine-grained token，只授权本仓库，权限 Contents 和 Workflows 设为 Read and write。
- Settings → General → Features 勾选 Issues（fork 默认关闭），冲突通知才能发出来。

## 本地运行

```
bash .github/lowbw/automerge.sh 1.5.6      # 不推送，只在本地生成 lowbw-1.5.6
PUSH=1 bash .github/lowbw/automerge.sh     # 最新版本，并推送
```
