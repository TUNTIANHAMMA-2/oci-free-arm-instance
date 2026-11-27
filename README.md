# OCI Always Free ARM：单次尝试、安全停止

用 OCI Python SDK 在账户 **Home Region** 尝试创建一台 `VM.Standard.A1.Flex`。
固定名称 `oci-osaka-arm`、**2 OCPU / 12 GB RAM**、**50 GB 启动卷 / 10 VPU/GB**；不启用自动性能调整，不自动切换规格、区域、镜像或 AD。

依据 [Oracle Always Free 官方说明](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)：A1 当前免费额度相当于 2 OCPU / 12 GB，启动卷与块存储合计 200 GB。不是旧教程中的 4 OCPU / 24 GB。免费政策可能变化，请自行核对控制台额度与账单；本工具不保证账户永不产生费用，也不管理备份、网络等其他资源。

## 配置与运行

在自己的 fork → Settings → Secrets and variables → Actions 添加这 **10 个 Secrets**：

| Secret | 内容 |
| --- | --- |
| `OCI_CLI_USER` | API 用户 OCID |
| `OCI_CLI_TENANCY` | Tenancy OCID |
| `OCI_CLI_FINGERPRINT` | API 密钥指纹 |
| `OCI_CLI_KEY_CONTENT` | 完整 PEM 私钥内容；不是文件路径 |
| `OCI_CLI_REGION` | Home Region 标识，如 `ap-osaka-1` |
| `OCI_COMPARTMENT_ID` | 实例目标 compartment，可为根 tenancy |
| `OCI_SUBNET_ID` | 已有、可用且允许公网 IP 的 subnet OCID |
| `IMAGE_ID` | 该区域明确的 Ubuntu 24.04 aarch64 镜像 OCID |
| `AD_NAME` | 账户在该区域的完整 AD 名称 |
| `SSH_PUBLIC_KEY` | 单行 SSH 公钥；不是 SSH 私钥 |

API 用户必须能读取 tenancy、区域订阅、全部活动子 compartments、全部实例与卷、AD、指定网络和镜像，以及创建目标实例。任何资源读取被拒绝都会停止；不会因为权限不足而跳过资源。网络可放在同 tenancy 的另一个已枚举 compartment。

在 Actions 中手动运行工作流。每小时 UTC 第 `7,22,37,52` 分钟安排一次；GitHub 调度仅为 best-effort，可能延迟或漏发。每次执行最多调用一次 launch，没有内部重试循环；launch 禁用 SDK 重试。

工作流只使用内置 `github.token`（`contents: read`、`actions: write`），**不需要自定义 PAT 或 Discord webhook**。成功、发现已有 A1、配置/权限/配额错误、结果不确定或步骤未执行时，都会尝试禁用自己的 `create-vm.yml`，再读取状态验证。禁用或回读失败会使任务失败，请立即手动禁用并检查账户。

## 本地只读检查

使用 Python 3.11；先通过安全方式将上述同名变量注入当前进程，不要把私钥写入仓库或命令行。

```sh
python -m pip install -r requirements.txt
python scripts/provision.py --check-only
```

`--check-only` 执行相同的只读预检，从不 launch，也不调用 GitHub。测试不依赖 OCI SDK、不访问云端；Python 依赖仅标准库，workflow shell 测试另需 Bash：

```sh
python -m unittest discover -s tests -v
```

## 安全边界与结果

- 通过 `get_tenancy.home_region_key` 和区域订阅映射验证 Home Region。
- 用 `access_level=ANY`、`compartment_id_in_subtree=True` 枚举活动子 compartments，包含根 tenancy，并逐个读取；列表分页不得丢失。任何一个读取失败都不创建。
- 每次尝试前枚举所有 compartments 的实例；除 `TERMINATED` 外，只要任何位置存在 A1（包括 `STOPPED`、`TERMINATING`、其他名字）就停止，不会声称新建成功。
- 枚举全部 compartments、全部 AD 的启动卷与块卷，计算所有非 `TERMINATED` 卷；现有大小加 50 GB 超过 200 GB 就停止。
- 验证 subnet、AD、Ubuntu 24.04 aarch64 镜像及 A1 兼容性。launch 使用固定配额、SSH 公钥元数据与由 tenancy / region / 名称派生的稳定 UUID5 幂等 token。
- launch 返回后必须 `get_instance` 回读同一实例并核对规格、位置、名称和状态，才报告 `created`。这只验证 OCI 接受创建，不表示系统或 SSH 已就绪。
- 仅明确的容量不足或回读前的 HTTP 429 允许下次调度。超时、未知结果、创建后回读失败：`stop=true`、非零退出，先在控制台确认，**不要盲目重启**。
- 日志只有脱敏 JSON：`status`、`stop`、`instance_id`、`reason`；不输出完整 OCI 响应、私钥或配置。

| status | 退出码 | stop | 含义 |
| --- | --- | --- | --- |
| `created` | 0 | true | 新建结果已回读验证，停止调度 |
| `existing` | 0 | true | 已有 A1，未调用 launch |
| `checked` | 0 | true | 本地只读预检通过，未创建 |
| `capacity` / `throttled` | 0 | false | 本次未确认创建，下次调度可再试 |
| `error` / `uncertain` | 非零 | true | 需要人工检查，停止调度 |

工作流的绿色状态不等于创建成功，请看 `status` 和摘要。修正问题、检查云端资源后，才手动重新启用工作流。

**并发限制：** GitHub concurrency 只串行化本仓库此工作流，不是 OCI 账户级锁。启动前务必手动停掉其他仓库、脚本和控制台的并行创建操作；预检与创建不是原子事务，幂等 token 也不是永久锁。不要并行运行本地 launcher。失败时本工具不会自动删除已有实例或卷。

## License

[MIT](LICENSE)。基于 heykapil/oci-free-arm-instance 重写安全执行逻辑。
