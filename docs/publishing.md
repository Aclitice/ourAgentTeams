# 发布 ouragentteams 到 PyPI

发行目标为 0.3.0（Beta）。项目维护者已确认拥有 PyPI `ouragentteams` 权限。
2026-12-06 查询索引时已有 0.1.0，项目 URL 仍指向旧仓库；新版元数据指向 Aclitice/ourAgentTeams。
更新 GitHub 功能分支不等于发布到 PyPI。
维护者已决定本轮只提交发布准备，暂不上传；以下标签步骤留待后续明确发布时执行。

## 维护者一次性配置

在 [PyPI 项目管理](https://pypi.org/manage/projects/) 打开 ouragentteams → Manage → Publishing，
添加 GitHub Trusted Publisher：

| 字段 | 值 |
| --- | --- |
| Owner | Aclitice |
| Repository | ourAgentTeams |
| Workflow | publish-pypi.yml |
| Environment | pypi |

无需在仓库或聊天中提供 API token。GitHub 工作流用短期 OIDC 凭据上传；
[PyPI 官方配置说明](https://docs.pypi.org/trusted-publishers/adding-a-publisher/)。
工作流仅由版本标签触发，不在功能分支普通提交或 PR 中上传。

## 验证与发布

1. `python -m pytest -q`，构建 wheel 和源码包，`python -m twine check --strict dist/*`。
2. 在全新环境正常安装 wheel，再从仓库外运行 `init --yes` 的真实模型验收。
3. 核对功能分支 CI，包含 Linux/macOS/Windows 安装冒烟测试；安装冒烟不冒充三平台模型任务验收。
4. 将与 pyproject.toml 版本一致的标签（本版 `v0.3.0`）放在已验证提交上，再推送标签。
5. `publish-pypi.yml` 再次运行回归、构建、严格元数据检查和独立安装；全部通过才进入 PyPI 上传。
6. 核对 PyPI JSON 中的版本、文件摘要与新安装结果。只有这一步成功，才对外说 `pip install ouragentteams` 已更新。

标签可直接引用 feature/evidence-driven-team 的提交，不需要合并或修改 main。
版本上传后不能靠覆盖同名文件修复；修复需增加版本号。不要为了重试上传而强推已发布标签。
若 Trusted Publisher 尚未配置，保留验证过的包和 GitHub 提交，明确报告未发布，不能把旧 0.1.0 当作本次成果。

## 无需克隆的开发安装

发布之前或需要功能分支时，可用：

```bash
pipx install 'git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team'
ouragentteams init
```

发布之后可用 `pipx install 'ouragentteams>=0.3.0'`。已有环境用 `pipx upgrade ouragentteams`。
普通 pip 用户在虚拟环境里执行 `python -m pip install --upgrade 'ouragentteams>=0.3.0'`。
本次优先发布原生 Python 包，没有加 npm 安装器；npm 包装仍需额外管理 Python 和模型服务。
