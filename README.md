# k8s-hotfix

将本地代码文件热修到远程 K8s Pod 的 MCP 工具。
自动遍历所有 Pod 副本，MD5 校验，supervisorctl 重启。

## 安装

### 前提

- Python ≥ 3.10
- OpenCode（或其他 MCP 客户端）
- 跳板机能 SSH 连通，跳板机上配好 kubectl + K8s 权限

```bash
bash install.sh
vi config.yaml            # 填入跳板机、K8s 信息
```

将 k8s-hotfix 加入 OpenCode 配置的 `mcp` 段，然后重启 OpenCode。

### 验证

```bash
hotfix_preview(local_path="/path/to/your/file.py")
```

返回文件映射、Pod 列表、后缀校验等信息即为安装成功。

## 配置

`config.yaml` 与 `server.py` 同目录，全局唯一，一次配置所有项目共用。

顶层 `server` 和 `k8s` 为默认值，每个 service 可单独覆盖以支持多环境。
公共配置通过 YAML 锚点定义，各环境用 `<<:` 继承，避免重复。

```yaml
server:
  host: 192.168.1.100          # 跳板机 IP
  port: 22
  user: root
  password: "your-password"  # SSH 密码，或改用 key_file
  temp_dir: /tmp/k8s-hotfix

k8s:
  namespace: demo

_defaults:
  webapp: &default-webapp
    allowed_extensions: [".py"]
    pod_prefix: webapp
    container: webapp
    app_root: /app/backend
    local_prefix: src/backend/
    restart: supervisor
    supervisor:
      config: /etc/supervisor/supervisor-app.conf
      program: uwsgi

  celery: &default-celery
    allowed_extensions: [".py"]
    pod_prefix: celery-worker
    app_root: /app/backend
    local_prefix: src/backend/
    restart_command: "CID=$(kubectl get pod {pod} -n {namespace} -o jsonpath='{{.status.containerStatuses[0].containerID}}' | sed 's|docker://||') && docker restart $CID"

services:
  webapp:
    <<: *default-webapp
  celery:
    <<: *default-celery
```

### 关键字段

| 字段 | 说明 |
|------|------|
| `server.password` / `key_file` | SSH 认证（二选一），密码在 paramiko 内存中传递，不落命令行 |
| `temp_dir` | 跳板机上的临时目录，scp 上传后从这里 kubectl cp 到 Pod |
| `local_prefix` | 从本地绝对路径中定位此字符串，剥离后拼上 `app_root` 得到 Pod 路径 |
| `pod_prefix` | `kubectl get pod -n <ns> -o name \| grep <前缀>` 匹配所有副本，逐个热修 |
| `allowed_extensions` | 只允许这些后缀的文件被热修，防误操作 |
| `supervisor.config` | supervisor 配置文件路径（`-c` 参数），K8s exec 环境不能用 `-s` |
| `restart_command` | 自定义重启命令，支持 `{namespace}`、`{pod}`、`{container}` 变量（例：celery 用 docker restart） |
| `supervisor.*` | supervisor 方式重启（当 `restart_command` 未设置且有 supervisor 时自动使用） |

### 多服务 / 多环境

通过 `_defaults` 定义多组公共锚点，各 service 继承后按需覆盖：

```yaml
_defaults:
  webapp: &default-webapp
    pod_prefix: webapp
    app_root: /app/backend
    ...
  celery: &default-celery
    pod_prefix: celery-worker
    app_root: /app/worker
    ...

services:
  webapp:
    <<: *default-webapp
  celery:
    <<: *default-celery
```

调用时通过 `service` 参数选择组件。

### 路径映射逻辑

本地路径 → Pod 路径：

```
/home/user/project/src/backend/api/views.py
                  └── local_prefix: src/backend/ ──┘
                                     api/views.py
                    ┌── app_root: /app/backend ──┐
                    /app/backend/api/views.py
```

## 使用

```bash
# 热修 webapp
hotfix_file(local_path="/path/to/your/file.py")

# 热修 celery（使用 kubectl delete pod 重启）
hotfix_file(local_path="/path/to/celery/file.py", service="celery")

# 预览
hotfix_preview(local_path="/path/to/your/file.py")
hotfix_preview(local_path="/path/to/celery/file.py", service="celery")

# 查询状态
hotfix_status()
hotfix_status(service="celery")
```

## MCP Tools

| Tool | 功能 | 必填参数 | 可选参数 |
|------|------|----------|----------|
| `hotfix_file` | scp → kubectl cp(全部副本) → MD5 → supervisorctl 重启 | `local_path` | `service`（默认 webapp）、`skip_restart` |
| `hotfix_preview` | 预览文件映射和校验结果 | `local_path` | `service` |
| `hotfix_status` | 查询所有 Pod 副本的 supervisor 状态 | — | `service` |

## 架构

```
hotfix_file(local_path, service)
        │
  ┌─────┴─────┐
  │  MCP      │
  │  Server   │  paramiko SSH
  └─────┬─────┘
        │
  ┌─────┼─────┐
  scp  cp   restart
  │     │     │
 跳板机 → Pod → uwsgi
```

## 常见问题

### SSH 认证失败

检查 `config.yaml` 中 `host`、`user`、`password` / `key_file`。
在终端用 `ssh user@host` 手动测试能否连通。

### 找不到 Pod

确认 service 对应的 `k8s.namespace` 和 `pod_prefix` 正确。
在跳板机上手动执行 `kubectl get pod -n <namespace> -o name | grep <prefix>` 验证。

### 多环境

可在 `_defaults` 定义多组组件锚点，各环境按需覆盖 `server` 和 `k8s`。未配置时使用顶层默认值。

### supervisorctl 重启失败

确认 `supervisor.config` 路径正确（K8s exec 环境需用 `-c` 指定配置，不支持 `-s` socket）。
通过 `hotfix_status()` 查看当前状态。

### 配置文件放哪

`config.yaml` 必须与 `server.py` 在同一目录，全局唯一。
无需在每个项目根目录放配置文件。

## 安全

- SSH 密码在 paramiko 内存中传递，不出现在进程命令行
- 推荐 SSH 密钥认证（配置 `key_file` 字段）
- `config.yaml` 含敏感信息，确保文件权限为仅自己可读
