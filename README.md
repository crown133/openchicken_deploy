<p align="center">
  <img src="https://github.com/user-attachments/assets/c2f7c245-8217-46a1-8d1e-e0ba967cd969" alt="MicroDuck upstream robot" width="820">
</p>

<h1 align="center">OpenChicken Deploy</h1>

<p align="center"><em>基于 MicroDuck 的双足机器人部署与运控程序，使用强化学习策略驱动。</em></p>

本项目基于 [Pollen Robotics MicroDuck](https://github.com/pollen-robotics/microduck) 的
`daemon-v0.17.8`（`942e58e3aa6dbb28e7037203fff11866122c7567`）进行适配。
保留原版 Rust workspace、50 Hz 运控、ONNX 策略、Unix socket JSON-RPC 和服务划分，
面向 Radxa ZERO 3W 与 OpenChicken Z3W-A1 HAT。
图片来自上游，展示原版 MicroDuck；本仓库不是官方发布渠道。

策略训练参见 [microduck_rl](https://github.com/pollen-robotics/microduck_rl)。
代码按原版 [Apache-2.0](LICENSE) 许可证发布，原有版权说明保留。

## 新增与适配

- **14 个 XL330 + I²C 机身 IMU**：沿用 `DynamixelIo`，由运控程序拥有串口及传感器反馈，
  支持本机 LSM6DSV16X 机身 IMU；头部 BMI088 通过原有 tofd 链路提供状态。
- **统一手柄映射**：机器人直连蓝牙手柄和配套监控台 Xbox 采用相同动作组合键、
  原生 Start/Select 长按、四种摇杆模式和 0.1 死区。下面给出完整映射。
- **配置化技能**：沿用原生策略槽、技能新增/删除/加载和按键绑定，不增加硬件访问进程。
- **Radxa 启动模板**：`deploy/radxa/` 提供当前目录布局的 robotd、tofd、监控桥接、
  padd、configd 服务模板。新加入的蓝牙服务模板需要在目标机安装和验收，不会因编译而启用。
- **监控接入**：配套监控台通过既有 agent 转发原生 IPC，读取运控已有的关节、电压、IMU 和策略状态。
  监控台源码属于同级独立项目；构建时将其必要的 agent/protocol 源码快照纳入部署包。

当前 **IPC API 49** 增加 embedded tracking 模型加载能力；手柄绑定沿用 API 48 的名称。升级时同时部署本次构建的 robotd、robotctl、padd/netpadd 等组件，RPC 字段不变。
原有 `[pad] a/b/x/y/lb/rb` 单键配置不再表示新映射，使用下文 `lb_*` 键；不会把旧单键技能自动搬到新组合键。
新增映射已经纳入代码测试，真实蓝牙连接、声音、动作效果及关机仍需在 Radxa 验收。

## 按键与动作

| 按键 | 行为 |
| --- | --- |
| LB+A | 坐下 / 站起 `sit_toggle` |
| LB+十字键↓ | 地面拾取 `ground_pick` |
| LB+十字键← | 左踢 `kick_left` |
| LB+十字键→ | 右踢 `kick_right` |
| LB+十字键↑ | 单次翻滚 `roulade` |
| LB+B | 立即请求停止并松力 `robot.relax` |
| Start 短按 | 首次初始化回默认姿态，之后切换策略使能/关闭 |
| Start 长按 1.5 秒 | 关闭策略、回默认姿态、保持力矩，摇杆恢复行走模式 |
| Select 短按 | 无操作 |
| Select 按住 2–4 秒后释放 | 原生 `robot.rest`：休息、断矩及舵机重启流程 |
| Select 持续达到 4 秒 | 原生 `robot.shutdown`：休息后关机 |

动作组合键按下触发一次，按住不重复。LB+B 优先于其他操作；LB+十字键不切换模式，
释放 LB 不补发模式切换。LB 按住时行走速度归零、暂停摇杆姿态输入，当前模式保留。
长按 Start/Select 后的释放不再触发短按。普通 A/B/X/Y/RB 不触发技能。
原生 Home 的可选灯光功能仍保留，取决于机型；它不属于监控台 Xbox 的本次映射。

## 摇杆模式

不按 LB 时，十字键直接选择模式：

| 选择 | 模式 | 左杆上下 | 左杆左右 | 右杆上下 | 右杆左右 |
| --- | --- | --- | --- | --- | --- |
| ← | 行走，默认 | 前进/后退 | 横移 | 未使用 | 转向 |
| ↑ | 头部 | 头俯仰 | 头偏航 | 颈俯仰 | 头侧倾 |
| → | 头部＋行走 | 前进/后退 | 转向 | 头俯仰 | 头偏航 |
| ↓ | 机身姿态＋头部 | 机身升降 | 机身侧倾 | 头俯仰 | 头偏航 |

头部和机身姿态模式发送零行走速度；退出机身姿态模式取消姿态偏移，退出头部控制进入行走时头部回中。
默认行走范围：前后 ±0.4 m/s、横移 ±0.3 m/s、转向 ±1.0 rad/s。
死区为 **0.1**：绝对值小于死区时为零，死区外直接使用原摇杆比例，不重新拉伸。
原生轴方向、增益及幅度由 `[pad_axes]`、`[pad_drive]`、`[pad_head]`、`[pad_body]` 定义。
配套监控台实现相同默认值；自定义原生轴配置目前不会自动同步至浏览器。

LT/RT 均按按压深度控制嘴部，两者同时按时取最大开度，沿用现有 PWM 标定范围和反向配置。
RT 达到 0.3 时持续合成雄鸡叫，按住不会重复起叫，松开后约 0.385 秒收尾；
LT 的 `wheee` 保留，两键同时发声时 RT 优先。开机仍播放原来的 3 秒公鸡打鸣录音。
API 51 的 `robot.sound {tag:"chirp",hold:true/false}` 控制持续鸡叫；不带 hold 的 chirp
继续播放原有录音。原生手柄和监控台需更新到配套版本（浏览器映射 v3）。

## 蓝牙配对与配置

`padd` 只读取 Linux 手柄输入并向 robotd 发送命令，不访问舵机。
配对由 `configd` 通过系统 BlueZ 完成。启用前需核对蓝牙适配器、输入设备权限、socket 路径和服务用户。
Radxa 模板使用 `openchicken1` 用户，其他机器应先修改模板路径与用户名。
configd 的 `--allow-user openchicken1` 授予该用户原生配置修改权限，不仅限于配对。

服务安装并启动后，将 Xbox 开机，按顶部 Sync 键直至快速闪烁，再在 Radxa 执行：

```sh
robotctl_bin=/home/openchicken1/openchicken_deploy/current/bin/robotctl
"$robotctl_bin" --config-socket /run/configd/configd.sock pad pair --timeout 30
"$robotctl_bin" --config-socket /run/configd/configd.sock pad status
```

需要解除配对时使用 `pad forget <MAC>`。配对后建立信任以支持重连，运行手柄驱动仍需 padd 服务。
`[netpad] enabled = true` 会选择 UDP 手柄入口；直连蓝牙应保持 false。
机器人直连输入与监控台输入分别是原生 IPC 客户端，操作时选择一个控制来源；本次没有新增跨客户端控制仲裁。

六个技能绑定可写入原生 robotd.toml，或通过 `robotctl pad bind` 修改，约一秒重读：

```toml
[pad]
lb_a = "sit_toggle"
lb_down = "ground_pick"
lb_left = "kick_left"
lb_right = "kick_right"
lb_up = "roulade"
lb_y = "" # 可设置为 beautiful_chicken
```

```sh
"$robotctl_bin" --robot-socket /run/robotd/robotd.sock \
  --pad-config /home/openchicken1/openchicken_deploy/config/robotd.toml \
  pad bindings --json
# 修改动作时，将 bindings --json 换成：pad bind lb_up <技能名>
```

LB+B、Start、Select 不作为可重绑定技能。空字符串取消对应技能绑定。
策略管理沿用 `policy --file <robotd.toml> list/add/remove/load/reset`；当前本地 ONNX 的 add
不自动解析旁置 manifest，持续时间等需显式传入。add/remove 使用普通输出分支以请求重载，
再用 `policy list --json` 读取结果。现有策略接口并不支持任意观测维度或动作语义。

## Embedded tracking 策略

加载器按 ONNX 输入接口识别策略；原生 `obs: float32[1,61]`（含现有 LSTM）保持原流程。
新增支持 `history: float32[1,10,48]` 与 `time_step: int64[1,1]`，输出 `action: float32[1,14]`，
batch 也可为动态维度。对应 RL 的 `microduck_supertracking_embedded_v1` 导出；
旧版外置 `motion_latent` 输入模型不属于此接口。

每个 tracking 模型独立维护十帧历史和帧计数。观测取原有 61D 的前 48D：
机身角速度 3、重力方向 3、关节相对 HOME 位置 14、关节速度 14、上一原始策略输出 14。
历史从旧到新，最后一行是当前观测。首次进入或重置时，先将观测的上一动作块清零，
再用当前观测填满十行，帧号归零；每次成功推理后帧号加一。归一化和动作参考由 ONNX 内部处理。
切换模型、停止后重新启动使用现有重置路径；更新其他槽位时保留未变模型的历史与帧号。

关节顺序和 HOME 必须与本机原生观测约定一致。动作仍走已有的目标角度、动作倍率、
头腿低通、电压倍率及增益处理，没有 tracking 专用输出调整，也不新增硬件访问。

作为现有技能安装即可，无新增 TOML 字段或 RPC 参数：

```toml
[[policy.skill]]
name = "tracking_v12"
path = "/home/openchicken1/openchicken_deploy/policies/tracking_v12/policy_embedded.onnx"
duration = 12.0
```

这里 12 秒适用于 600 帧、50 Hz 的动作，其他动作按自己的接口说明设置。
通过现有 `robot.do` / 手柄绑定触发，技能窗口到期交回原策略；ONNX 内部循环并不改变技能时长。
控制循环仍为 50 Hz，帧号是实际推理次数，不是墙钟秒数。
Hub 的 `obs_len` 不再作为固定 61D 的导入门槛，真实接口由 ONNX 加载器检查；
本地模型仍需显式设置技能时长，不自动读取旁置接口说明。

接口回归测试使用人工生成的小模型，不执行机器人动作：
`cargo test -p openchicken-control --test tracking_policy -- --ignored`，
需要本机可加载的 ONNX Runtime >= 1.23。实机性能和动作效果需在 Radxa 上另行验收。

## 构建与验证

使用 Rust 1.94.1 和原版 workspace；Linux 构建需相应的 libudev、音视频开发库。

```sh
cargo test --locked -p pad-map -p robotd-params -p robotctl
cargo build --locked --release -p robotd -p robotctl -p padd -p netpadd -p configd
```

Radxa 为 `aarch64-unknown-linux-gnu`。主机脚本使用 **Python 3.10+**，目标为现有 Debian 13 / Python 3.13 环境；构建使用 Docker
和 `build/radxa/Dockerfile` 中的 Rust 1.94.1 交叉编译环境。不连接机器人、不安装系统服务。

```sh
# 在 deploy 仓库根目录运行；首次准备镜像和依赖需要网络。
python3 build/radxa/run.py
# 已有镜像与 Cargo 缓存时完全离线构建。
python3 build/radxa/run.py --image-ready --offline --json
```

默认桥接源码取 `../console/openchicken_console/console`（当前监控仓库），也可传 `--console-source /absolute/path/to/console`。桥接包含 `protocol/pad.py` 和按键默认 JSON。agent 未显式设置 `pad_config` 时读取与 `agent.private.json` 同目录的 `robotd.toml`，显式设置仍优先。
只收集固定的机器人端文件，不包含监控前端及私有配置。缺失源码时直接报错。
`--cache-from <目录>` 可复用旧构建目录下的 `cargo/`、`target/`；正常使用无需此参数。

成功构建自动导出到 `dist/radxa/<build_id>/`，包含归档、`.sha256` 和 `build-info.json`。
例如 `v0.17.8-api48-20261103T083500Z-3828ce9`：软件版本、IPC API、UTC 时间、提交号。
含未提交修改时附 `-dirty-<源码摘要>`；同秒重名另加序号，不覆盖历史包。
缓存和构建日志位于 `.cache/radxa/`；失败的构建不会发布到版本列表。
Git 管理的源码和未忽略的新文件纳入快照，忽略的开发记录、缓存和产物不进入包。

包包含 ARM64 程序、监控桥接代码、参考配置和服务模板；运行依赖、每台机器的配置和
外部 ONNX 动作策略独立保留。模板仅作参考，不自动覆盖已安装服务。
完整上游安装器 `scripts/install.sh` 在本适配中仍非通用入口，不能套用上游发布钩子。

## 本地部署脚本与监控台接口

入口为 `<deploy仓库>/deploy/radxa/deploy.py`，可从任意工作目录调用。
第一版用于**已有 config/deps/policies/current 和 systemd 服务的机器人**，不做新机系统初始化、
服务模板安装或首次蓝牙启用。无需修改运控接口。脚本不访问 DXL/I²C，不发送 init/enable/relax。
部署前由操作员 Stop 松力，脚本通过已有 `robot.state` 确认 `enabled=false / bringup=Limp`。

```sh
python3 deploy/radxa/deploy.py list --json
python3 deploy/radxa/deploy.py status --target-file /path/to/target.json --json
python3 deploy/radxa/deploy.py apply --build-id <build_id> --target-file /path/to/target.json --json
python3 deploy/radxa/deploy.py rollback --target-file /path/to/target.json --json
```

目标文件格式见 [target.example.json](deploy/radxa/target.example.json)：

```json
{
  "profile_id": "openchicken1",
  "host": "openchicken1",
  "port": 22,
  "ssh_user": "root",
  "deploy_root": "/home/openchicken1/openchicken_deploy",
  "robot_socket": "/run/robotd/robotd.sock"
}
```

`profile_id/host/ssh_user/deploy_root` 必填。`port` 默认 22，`robot_socket` 默认如上；
可选 `known_hosts_file`、`identity_file` 为本机已有文件路径。不得填写密码或私钥内容。
`host` 支持 SSH 配置别名、主机名及 IP；端口应与监控台已确认的连接一致。
`deploy_root` 使用无空格的绝对 Linux 路径，运行用户仍由已安装服务定义。

脚本沿用 OpenSSH 配置、SSH agent 和环境中的 `SSH_ASKPASS` / `SSH_ASKPASS_REQUIRE`，
严格检查主机密钥，不接受未知主机；监控台沿用自己的主机信任及会话认证流程。
以管理员 SSH 管理系统服务，不调用 sudo。认证助手、密钥、密码不写入部署包或日志。
普通用户可以查询；更新/回退需要管理员。监控台需将子进程 stderr 作为诊断日志收集。

`--json` 的 stdout 为 JSON Lines：零至多个 `progress`，最后一个 `result`。
退出码 **0=success、1=failed、2=unknown**。SSH 中断导致无法确认切换结果时返回 unknown，
应执行 status，不自动重发 apply。参数用 subprocess 参数数组传入，不拼接 shell 命令。

```json
{"event":"progress","step":"upload","task_id":"20261103T083500Z-ab12cd34","message":"Uploading selected package"}
{"event":"result","status":"success","build_id":"示例版本","previous_build_id":"上一版本","profile_id":"openchicken1","task_id":"20261103T083500Z-ab12cd34"}
```

| 命令 | result 的主要字段 |
| --- | --- |
| `list` | `packages[]`：`build_id/build_info/package_path/size/sha256`；`skipped[]`：不完整或无效目录 |
| `status` | `current_release/build_id/build_info/services/robot_state/last_deployment`；状态读取失败另有 `robot_state_error` |
| `apply/rollback` | `task_id/profile_id/status/build_id/previous_build_id/current_release/services/verification`；失败附 `message` |
| 编译 `run.py --json` | `build_id/package_path/size/sha256/log_dir`；开始编译时 progress 也给出 `log_dir` |

早期失败可能还没有 build_id、verification 等字段，监控台不能假设它们必定存在。
`build_info` 含 `package_format=1`、版本/API、提交、dirty、构建时间、目标架构、源码及桥接摘要。
版本列表按构建时间倒序；列表读取旁置哈希，apply 才重新计算并校验完整归档。

更新先上传和校验，再停止服务、原子切换 `current`、启动并读取进程与运控状态。
默认更新 `tofd/robotd/openchicken-agent`；已启用或正在运行的 `configd/padd` 一并更新，
不因包内有程序就安装或启用服务。`config/`、`policies/`、`deps/` 和 systemd 启用状态不变。
失败不自动来回切版本。旧发布保留，rollback 恢复最近一次切换前的发布及当时运行的服务。
结果写入板端 `state/deployments/<task_id>.json` 和 `last.json`，便于断连后查询。
脚本不修改监控台档案；监控端按稳定 profile_id 保存命令结果、包摘要及日志。

监控端只需配置后端电脑上的 deploy 仓库绝对路径，并调用上述入口。
应对每台机器人串行执行部署任务；脚本不另建任务队列或后台管理服务。
本机脚本验证：`python3 -m unittest discover -s deploy/radxa/tests -v`，不需要机器人。

## 程序结构

| 组件 | 职责 |
| --- | --- |
| robotd / openchicken-control | 运控、观测、ONNX 推理、Dynamixel 和机身 IMU |
| robotctl | 原生命令行工具 |
| padd / netpadd / pad-map | 蓝牙/本机手柄、UDP 手柄及共享输入映射 |
| configd | 原生设备配置及蓝牙配对 |
| tofd | 头部传感器状态 |
| btd / mediad / updater | 保留原生 BLE、音视频及更新组件；是否启用由部署决定 |
| deploy / build | 配置模板与构建工具 |

本仓库上传源码、测试和公开配置模板。开发日记、实机测试记录、来源下载清单、私有身份文件、
签名材料、外部策略部署包、构建输出及原上游发布工作流不随仓库上传，保留在开发电脑。
