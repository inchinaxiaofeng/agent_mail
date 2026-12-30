# 分支与正式发布

## 统一版本规范（`X.Y.Z`）

| 版本位 | 变更类型 | 更新通知策略 |
| --- | --- | --- |
| `X`（Major） | 破坏性变更（Breaking） | 自动通知，附本版本重写的功能摘要与迁移说明 |
| `Y`（Minor） | 新特性 / 协议扩展（Feature） | 自动通知，附本版本重写的功能摘要（不复用旧版文案） |
| `Z`（Patch） | 缺陷修复 / 细节修正（Bugfix） | 静默发布，不主动推送全员更新通知 |

| 分支或标签 | 用途 |
| --- | --- |
| `main` | 稳定版，默认分支及正式客户端的 OTA 来源。仅接收已验收版本和修复 |
| `dev` | 下一版本的集成分支，日常改动和功能分支先进入这里。开发构建只作为 Actions 工件 |
| `vX.Y.Z` | 正式版标签。仅在提交已进入 main 后创建，发布后不移动 |
| `dist/vX.Y.Z` | 临时传递正式签名 APK 的独立分支，只包含该 APK。发布核验后移除 |

## 发布准备

1. 在 dev 中对齐 Python 包与 CLI、Android versionName 及移动界面版本，递增 Android versionCode。Float 保留独立的单调版本。正式移动端默认跟踪 main。
2. 用干净工作树验证 Python、浏览器、Android 和 Float。用 JDK 21 和 Android SDK 35 在 android 目录执行 `./gradlew testDebugUnitTest assembleRelease`。使用维护者保管的发布密钥，在本机用 apksigner 签名。只允许公钥的证书摘要进入源码仓。私钥和口令在仓库外保管并备份。
3. 在源码根目录验证 wheel 带有内部会话转交脚本。源码目录本身有这个文件，直接从源码运行测试不能发现漏包。

```bash
wheel_dir=$(mktemp -d)
python -m pip wheel --no-deps --wheel-dir "$wheel_dir" .
adapter=skills/agent-mail/scripts/agy_autopilot_gate.py
unzip -p "$wheel_dir"/agent_mail-*.whl "$adapter" | cmp - "$adapter"
```

   升级前在独立环境安装候选 wheel，确认包含 `agent_mail.review_router`、`agent_mail.review_projects`、`agent_mail.review_followup` 和网页资源。执行 `python -m unittest tests.test_review_router tests.test_review_projects tests.test_review_followup` 并核对 `node tests/review_followup_gate.cjs`。升级后用已有的交办和跟进记录核对待审状态、会话链接和原问题编号，避免重复提交。

4. 在源码根目录运行以下命令。签名 APK 放在源码仓外，文件名与标签对应。先写好 `releases/$tag.md`，让签名包校验值与发布说明随源代码一起评审。

```bash
tag=v1.0.0
apk="/path/to/agent-mail-$tag.apk"
bash scripts/verify-android.sh "$(command -v apksigner)" "$apk" "${tag#v}"
(cd "$(dirname "$apk")" && shasum -a 256 "$(basename "$apk")") > "releases/$tag.sha256"
```

## 发布与核对

1. 确认 dev 的检查通过，将已验收的提交合入 main。使用下列命令暂存已签名的公开安装包并创建版本标签。发布工作流要求 main 包含标签所指提交，且包名、版本、文件摘要和签名证书均匹配。
2. 在 GitHub 的 Publish Agent Mail 工作流核对正式 Release、附件和 SHA256SUMS。从 Release 重新下载核对后删除本次临时分支。若失败，先核对标签、资产与工作流结果，避免重复发布或覆盖正式版。

```bash
git fetch origin
blob=$(git hash-object -w "$apk")
tree=$(printf '100644 blob %s\tagent-mail-%s.apk\n' "$blob" "$tag" | git mktree)
stage=$(git commit-tree "$tree" -m "Stage signed Android package for $tag")
git push origin "$stage:refs/heads/dist/$tag"
git tag -a "$tag" origin/main -m "Agent Mail $tag"
git push origin "refs/tags/$tag"
# 完成下载核验后执行
git push origin --delete "dist/$tag"
```

3. 让 dev 包含 main 的正式提交，再进入下一开发版本。修复稳定版时从 main 建修复分支，使用新的补丁版本，完成后同步回 dev。

## 已有标签的发布重试

只有在确认标签仍指向已验收的源代码、GitHub 尚无对应 Release、签名包与标签中的摘要相符时，才使用此流程。先将工作流修复同步至 main，然后执行 `git push origin origin/main:refs/heads/publish/v1.0.0`。流水线先确认发布脚本属于 main，再切回原标签构建并验证。发布成功后移除当前重试分支和安装包暂存分支。不要移动正式标签。
