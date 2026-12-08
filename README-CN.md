# openflex_gui

[English](./README.md) | 中文

---

![封面](./image/cover.png)


基于 PySide6 的 OpenFlex 全身 VR 控制系统管理界面。

## 概述

桌面控制面板，用于管理 CAN 总线接口、检查电机状态、启动/停止集成机器人 bringup 和 VR 遥操作启动文件。设计目的是让操作员无需输入终端命令即可启动整个机器人系统。

界面包含整机控制、电机管理、传感器和部署中心四个页面。部署中心的每张任务卡片都对应脚本中的一个入口；需要参数的任务会打开专用配置对话框，确认后再调用脚本，不再提供通用任务输入框。

部署参数按任务区分：VR 安装选择 Pico/Quest 并确认 USB 连接，相机配置填写四个相机序列号，雷达配置填写网络尾段，KCAN 配置选择是否卸载 PCAN。下载与更新、环境安装和编译直接确认执行。任务运行过程中只有检测到 sudo 提示时才会显示专用密码对话框，密码仅写入当前 PTY，不会写入 GUI 日志或配置文件。

## 功能

- **CAN 总线管理**：启用/禁用全部 6 个 CAN 接口（can0-can5），覆盖手臂、头部、升降台和底盘
- **电机状态检查**：查询所有电机子系统（升降台 CANopen、底盘 RS06 转向、底盘 UM 轮毂电机、双臂、头部）
- **整机控制**：启动完整的机器人控制栈（`integrated_robot_bringup.launch.py`）
- **VR 遥操作**：启动/停止 VR 遥操，可选底盘控制模式
- **组合启动**：独立启动并停止整机控制与 VR 遥操作；不改变 CAN 启用状态，默认使用 `vr_chassis:=true`
- **电量监控**：通过串口接口显示电池电量
- **启动与进程管理**：启动时用 QtWebEngine 实时渲染包内 HTML 动画（失败时回退 GIF），再请求一次串口授权后进入控制台；关闭前失能底盘并优雅停止进程，GUI 意外退出或主线程长时间无响应时由轻量监视进程清理已登记的子进程组

进程卡死保护器无法启动时，控制台会显示错误并停止启动，不会在缺少卡死保护的状态下继续运行。

启动动画直接播放包内 `openflex_gui/assets/OpenFleX-launch-vision.html`（`?mode=splash`），由 QtWebEngine 按屏幕分辨率实时绘制，帧率跟随显示器刷新率。窗口取主屏可用区域宽、高各 70% 以内的最大 16:9 尺寸并居中；页面使用无痕配置，不写缓存、不访问网络，动画播完（页面置位 `window.__openflexAnimationFinished`）或 8 秒超时后进入控制台。修改该 HTML 即可更新开机动画，无需重新导出。

以下情况自动回退到包内 `openflex_launch_animation.gif`（按 16:9 等比例缩小，最大 800×450）：未安装 QtWebEngine、HTML 文件缺失、页面 4 秒内未加载完成或加载失败。动画已开始播放后渲染进程异常时不再回退，直接进入控制台。

## CAN 配置

| 接口 | 波特率 | 功能 |
|------|--------|------|
| `can0` | 1 Mbps | 右臂（Robstride） |
| `can1` | 1 Mbps | 左臂（Robstride） |
| `can2` | 1 Mbps | 头部（Robstride） |
| `can3` | 1 Mbps | 升降台（CANopen） |
| `can4` | 1 Mbps | 底盘驱动（UM 轮毂电机） |
| `can5` | 1 Mbps | 底盘转向（RS06） |

## 使用方法

```bash
# 编译

---
cd ~/openflex_all/openflex_ws
colcon build --packages-select openflex_gui

# 运行

---
ros2 run openflex_gui openflex_gui
```

整机控制区域还提供“启动整机控制+VR”和“停止整机控制+VR”。组合启动不会启用或禁用 CAN；它启动整机控制后每 5 秒检查控制器状态，控制器就绪后启动 VR。VR 默认使用已勾选的“VR 控制底盘速度”选项。

## 前置条件

- Python 3、PySide6
- ROS 2 工作空间已 source
- CAN 辅助脚本（`enable_can_helper.sh`、`disable_can_helper.sh`）
- `openarmx_arm_driver` 包（用于电机状态查询）
- `openarmx_integrated_bringup` 包（用于机器人启动）
- `openarmx_teleop_vr`、`openflex_vr_bridge`、`swerve_bringup` 包（用于 VR 遥操启动）

## 许可证

本作品采用知识共享 署名-非商业性使用-相同方式共享 4.0 国际许可协议 (CC BY-NC-SA 4.0) 进行许可。

版权所有 (c) 2026 成都长数机器人有限公司 (Chengdu Changshu Robot Co., Ltd.)

详情请参阅 [LICENSE_CN.md](LICENSE) 文件或访问：http://creativecommons.org/licenses/by-nc-sa/4.0/

## 致谢

本包是 OpenArmX 机器人平台生态系统的一部分，专为协作机器人领域的研究和工业应用而开发。

---

## 📞 联系我们

### 成都长数机器人有限公司
**Chengdu Changshu Robotics Co., Ltd.**

| 联系方式 | 信息 |
|---------|------|
| 📧 邮箱 | openarmrobot@gmail.com |
| 📱 电话/微信 | +86-17746530375 |
| 🌐 官网 | <https://openarmx.com/> |
| 🌐 文档 | <http://docs.openarmx.com/> |
| 📍 地址 | 天津经济技术开发区西区新业八街11号华诚机械厂 |
| 👤 联系人 | 王先生 |

## 桌面导航

从桌面打开 **OpenFlex 控制台 → 导航**。在导航页面选择已有地图，再点 **开启导航**，
在弹窗中选择运动方式（朝前 / 全向）和定位方式（相机 / 雷达）后开始导航。
退出 RViz 或点击页面的 **停止** 会结束这次导航。

地图列表右侧 **＋** 仅创建新的 `map_v1`、`map_v2` 等编号文件夹。
选择新地图后点击 **建图**，在弹窗中选择 **相机模式**（相机加雷达）或 **雷达模式**（只用雷达，不启动相机），再点 **开始建图**。
点击 **停止** 结束建图后，地图会自动导出，可直接 **开启导航**。雷达模式建的地图只能用雷达模式导航；
已有地图只能用原来的模式继续建图。需要标注时点击 **编辑**，用画笔把未建好的区域标记为禁行区，
橡皮擦只移除标注，然后点击 **导出**。已导出的地图也可以重新编辑并导出标注。
地图目录由工作空间位置推导，默认是 `openflex_ws` 同级的 `openflex_maps`。
每张地图包含 RTAB-Map 数据库、原始占据图和标注后的导航图。迁移时保留整个地图目录。

在 Humble 上使用部署中心编译工作空间。相机和雷达参数继续由部署中心生成，RTAB-Map 从当前用户的
`~/.openflex/cameras_config.yaml` 和 `~/.openflex/lidar_config.yaml` 读取。
如已从外部终端启动导航、底盘或传感器节点，先结束该会话再从控制台启动。
