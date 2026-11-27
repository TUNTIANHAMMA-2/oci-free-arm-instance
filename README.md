# OCI Debian 13 ARM：90秒重试、安全停止

用 OCI Python SDK 在账户 **Home Region** 尝试创建一台 `VM.Standard.A1.Flex`。
固定名称 `oci-osaka-arm`、**2 OCPU / 12 GB RAM**、**50 GB 启动卷 / 10 VPU/GB**；不启用自动性能调整，不自动切换规格、区域、镜像或 AD。

依据 [Oracle Always Free 官方说明](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)：A1 当前免费额度相当于 2 OCPU / 12 GB，启动卷与块存储合计 200 GB。不是旧教程中的 4 OCPU / 24 GB。免费政策可能变化，请自行核对控制台额度与账单；本工具不保证账户永不产生费用，也不管理备份、网络等其他资源。

## 配置与运行

常驻服务通过受保护的环境文件提供以下10个变量；手动 GitHub 工作流使用同名 Secrets。不要提交凭据：

| Secret | 内容 |
| --- | --- |
| `OCI_CLI_USER` | API 用户 OCID |
| `OCI_CLI_TENANCY` | Tenancy OCID |
| `OCI_CLI_FINGERPRINT` | API 密钥指纹 |
| `OCI_CLI_KEY_CONTENT` | 完整 PEM 私钥内容；不是文件路径 |
| `OCI_CLI_REGION` | Home Region 标识，如 `ap-osaka-1` |
| `OCI_COMPARTMENT_ID` | 实例目标 compartment，可为根 tenancy |
| `OCI_SUBNET_ID` | 已有、可用且允许公网 IP 的 subnet OCID |
| `IMAGE_ID` | 本账户已准备好的 Debian 13 ARM 自定义镜像 OCID |
| `AD_NAME` | 账户在该区域的完整 AD 名称 |
| `SSH_PUBLIC_KEY` | 单行 SSH 公钥；不是 SSH 私钥 |

API 用户必须能读取 tenancy、区域订阅、全部活动子 compartments、全部实例与卷、AD、指定网络和镜像，以及创建目标实例。任何资源读取被拒绝都会停止；不会因为权限不足而跳过资源。网络可放在同 tenancy 的另一个已枚举 compartment。

常驻服务按开始时间间隔90秒重试，只允许容量不足或明确429继续。慢请求必须先完成，不并发、不补发积压请求。每次最多一次 launch，禁用 SDK launch 重试。GitHub 工作流已移除 cron，仅保留手动维护；部署服务后应保持工作流关闭。

## Linux 常驻服务

使用没有 sudo 权限、不可交互登录的专用账户 `oci-arm-retry`。程序放在 root 所有的 `/opt/oci-arm-retry`，独立环境位于 `.venv`；凭据写入 `/etc/oci-arm-retry/environment`，权限 root:root 0600。该文件使用 systemd EnvironmentFile 格式，PEM 可放在跨行双引号值中，不要通过 shell eval 读取配置。

将 `deploy/oci-arm-retry.service` 安装到 `/etc/systemd/system/`，先运行只读预检，再验证并启动：

```sh
sudo systemd-analyze verify /etc/systemd/system/oci-arm-retry.service
sudo systemctl daemon-reload
sudo systemctl enable --now oci-arm-retry.service
sudo systemctl status oci-arm-retry.service --no-pager
sudo journalctl -u oci-arm-retry.service -n 10 --no-pager
```

状态目录 `/var/lib/oci-arm-retry` 由专用账户所有，权限0700。进程持有 Linux 文件锁，每次尝试前先持久写入 `.stopped.json`，只有明确可重试结果才清除。成功、错误、人工中断或未知结果都会保留标记；服务不自动重启失败进程。即使重启服务或主机，存在标记时也不会创建。管理员必须先核实 OCI 实例与卷，再归档标记并恢复；不要盲目清除 `attempt_in_progress` 或 `uncertain`。

手动停止：`sudo systemctl stop oci-arm-retry.service`。预算只是预警，不是消费硬上限。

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
- 验证 subnet、AD、本账户 Debian 13 ARM 自定义镜像及 A1 兼容性；不自动回退 Ubuntu。launch 使用固定配额、SSH 公钥元数据与由 tenancy / region / 名称派生的稳定 UUID5 幂等 token。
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

**并发限制：** GitHub concurrency 和 Linux 本机文件锁都不是 OCI 账户级锁。启动前务必停掉其他主机、仓库、脚本和控制台的并行创建操作；预检与创建不是原子事务，幂等 token 也不是永久锁。失败时本工具不会自动删除已有实例或卷。

## QQ 状态通知

常驻服务可通过同一受保护的 EnvironmentFile 提供 `QQ_APP_ID`、`QQ_CLIENT_SECRET`、`QQ_TARGET_ID`。三项必须全部配置；不通过模型或聊天代理发送。

计数持久保存在服务器的 `notifications.json`：每50次实际尝试发一次状态，创建成功立即通知；已有实例或异常停止也会发状态。成功恰好发生在第50次时只发一条包含累计次数的成功通知。通知失败保留待发送事件，后续重试；成功后只重试通知，不再调用 OCI。发送响应丢失或回执落盘前崩溃时可能出现重复通知，不能提供跨系统严格一次投递保证。

QQ 主动消息权限、平台限流和配额由 QQ 决定。接口消息 ID 只证明平台已接收，不证明用户已查看。不要为排查通知问题重新创建云实例。

## License

[MIT](LICENSE)。基于 heykapil/oci-free-arm-instance 重写安全执行逻辑。
