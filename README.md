# Remote CUA Ops MCP Plugin (VMware `nogui` + Windows Server)

后台远程运维操作插件：通过 VMware Workstation 无头虚拟机（`nogui`）运行 VPN、堡垒机、`mstsc`、`Xshell`、`ToDesk`、`向日葵` 等远控工具，**完全不占用宿主机鼠标键盘**，同时开放受控的 Shell 执行、剪贴板粘贴、Xshell 日志读取与宿主机本地串口操作。

## 目录结构

- `config.example.json`：配置示例（复制为本地 `config.json` 并填入本机 VMware 路径、VM IP、端口与自定义认证 Token）
- `vm_worker/`：放到虚拟机内运行的零依赖 Worker Daemon（PowerShell + 内嵌 C# `SendInput`/截屏）
  - `worker.ps1`：HTTP 控制服务（默认端口 `18765`）
  - `start_worker.bat`：手动启动脚本
  - `register_autostart.ps1`：注册开机登录自启动计划任务 + 创建 `C:\xshell_logs`
- `host_mcp/`：宿主机 MCP Server（Python `uv` 项目）

## 接入 MCP 客户端（如 Antigravity / Claude Desktop / Cursor）

在 MCP 配置文件中添加：

```json
{
  "mcpServers": {
    "remote-cua-ops": {
      "command": "uv",
      "args": [
        "--directory",
        "<path-to-remote-cua-ops>/host_mcp",
        "run",
        "remote-cua-mcp"
      ]
    }
  }
}
```
