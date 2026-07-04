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
hotfix_preview(local_path="/path/to/your/file.py", env="production")
```

返回文件映射、Pod 列表、后缀校验等信息即为安装成功。

## 配置

`config.yaml` 与 `server.py` 同目录，全局唯一，一次配置所有项目共用。

配置按环境分层。每个环境必须单独配置 SSH 连接信息，无全局默认值。
公共配置通过 YAML 锚点定义，各环境用 `<<:` 继承，避免重复。

```yaml
_defaults:
  webapp: &default-webapp
    allowed_extensions: [".py"]
    pod_prefix: web-app
    container: web
    app_root: /app/backend
    local_prefix: src/backend/
    supervisor:
      config: /etc/supervisor/supervisor.conf
      program: uwsgi

  celery: &default-celery
    allowed_extensions: [".py"]
    pod_prefix: celery-worker
    app_root: /app/worker
    local_prefix: src/worker/
    restart_command: "CID=$(kubectl get pod {pod} -n {namespace} -o jsonpath='{{.status.containerStatuses[0].containerID}}' | sed 's|docker://||') && docker restart $CID"

environments:
  production:
    server:
      host: 10.0.0.1
      port: 22
      user: root
      password: ""
      temp_dir: /tmp/hotfix
    k8s:
      namespace: production
    services:
      webapp:
        <<: *default-webapp
      celery:
        <<: *default-celery

  staging:
    server:
      host: 10.0.0.2
      port: 22
      user: root
      password: "your-password"
      temp_dir: /tmp/hotfix
    k8s:
      namespace: staging
    services:
      webapp:
        <<: *default-webapp
      celery:
        <<: *default-celery
        pod_prefix:
          - celery-worker
          - report-worker
```

### 关键字段

| 字段 | 说明 |
|------|------|
| `environments` | 按环境分组（production / staging / dev 等），每个环境独立配置 |
| `server.password` / `key_file` | SSH 认证（二选一），密码在 paramiko 内存中传递，不落命令行 |
| `temp_dir` | 跳板机上的临时目录，scp 上传后从这里 kubectl cp 到 Pod |
| `local_prefix` | 从本地绝对路径中定位此字符串，剥离后拼上 `app_root` 得到 Pod 路径 |
| `pod_prefix` | `kubectl get pod -n <ns> -o name \| grep <前缀>` 匹配所有副本，逐个热修。可设为字符串列表以同时匹配多个前缀 |
| `allowed_extensions` | 只允许这些后缀的文件被热修，防误操作 |
| `supervisor.config` | supervisor 配置文件路径（`-c` 参数），K8s exec 环境不能用 `-s` |
| `restart_command` | 自定义重启命令，支持 `{namespace}`、`{pod}`、`{container}` 变量（例：celery 用 docker restart） |

### 多环境设计

每个环境在 `environments` 下以独立的键存在，包含完整的 `server` + `k8s` + `services` 配置：

```
environments:
  production:    # 生产环境
    server: ...  # SSH 跳板机（各自独立）
    k8s:   ...   # 命名空间等
    services:    # 该环境下的服务
  staging:       # 测试环境
    server: ...  # 不同跳板机 / IP
    k8s:   ...
    services:
```

调用时通过 `env` 参数选择环境，`service` 参数选择该环境下的服务：
- `hotfix_file(local_path="...", env="production", service="webapp")`
- `hotfix_file(local_path="...", env="staging", service="celery")`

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
# 热修 production 环境的 webapp（env 必填）
hotfix_file(local_path="/path/to/your/file.py", env="production")

# 热修 production 环境的 celery
hotfix_file(local_path="/path/to/celery/file.py", env="production", service="celery")

# 热修 staging 环境的 webapp
hotfix_file(local_path="/path/to/your/file.py", env="staging")

# 预览
hotfix_preview(local_path="/path/to/your/file.py", env="production")
hotfix_preview(local_path="/path/to/celery/file.py", env="production", service="celery")

# 查询状态
hotfix_status(env="production")
hotfix_status(env="production", service="celery")
```

## MCP Tools

| Tool | 功能 | 必填参数 | 可选参数 |
|------|------|----------|----------|
| `hotfix_file` | scp → kubectl cp(全部副本) → MD5 → supervisorctl 重启 | `local_path`, `env` | `service`（默认 webapp）、`skip_restart` |
| `hotfix_preview` | 预览文件映射和校验结果 | `local_path`, `env` | `service` |
| `hotfix_status` | 查询所有 Pod 副本的 supervisor 状态 | `env` | `service` |

## 架构

```
hotfix_file(local_path, env, service)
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

检查对应环境的 `config.yaml` 中 `server.host`、`user`、`password` / `key_file`。
在终端用 `ssh user@host` 手动测试能否连通。

### 找不到 Pod

确认对应环境的 `k8s.namespace` 和服务的 `pod_prefix` 正确。
在跳板机上手动执行 `kubectl get pod -n <namespace> -o name | grep <prefix>` 验证。

### 多环境

`environments` 下每个环境有自己独立的 `server` 和 `k8s`，不会互相干扰。
同一环境内多个服务共享同一个跳板机，避免重复配置。

### supervisorctl 重启失败

确认 `supervisor.config` 路径正确（K8s exec 环境需用 `-c` 指定配置，不支持 `-s` socket）。
通过 `hotfix_status(env="...")` 查看当前状态。

### 配置文件放哪

`config.yaml` 必须与 `server.py` 在同一目录，全局唯一。
无需在每个项目根目录放配置文件。

## 安全

- SSH 密码在 paramiko 内存中传递，不出现在进程命令行
- 推荐 SSH 密钥认证（配置 `key_file` 字段）
- `config.yaml` 含敏感信息，确保文件权限为仅自己可读
