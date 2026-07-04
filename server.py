#!/usr/bin/env python3
import os
import sys
import re
import hashlib
import yaml
import paramiko
from mcp.server import Server, InitializationOptions
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def md5sum(filepath: str) -> str:
    """计算本地文件的 MD5"""
    h = hashlib.md5()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


CONFIG_PATHS = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml"),
]


def find_config(local_path: str | None = None, cwd: str | None = None) -> str:
    for p in CONFIG_PATHS:
        if os.path.exists(p):
            return p
    if local_path:
        search_dir = os.path.dirname(os.path.abspath(local_path))
        while True:
            candidate = os.path.join(search_dir, "config.yaml")
            if os.path.exists(candidate):
                return candidate
            parent = os.path.dirname(search_dir)
            if parent == search_dir:
                break
            search_dir = parent
    if cwd:
        candidate = os.path.join(cwd, "config.yaml")
        if os.path.exists(candidate):
            return candidate
    raise FileNotFoundError(
        f"未找到 config.yaml\n"
        f"  - 应当位于: {CONFIG_PATHS[0]}\n"
        "参考模板: config.yaml.example（与 server.py 同目录）"
    )


def load_config(config_path: str) -> dict:
    with open(config_path) as f:
        cfg = yaml.load(f, Loader=yaml.FullLoader)
    if not cfg:
        raise ValueError(f"配置文件为空: {config_path}")
    cfg["_config_path"] = config_path
    return cfg


def get_env_service(cfg: dict, env: str, service: str) -> tuple[dict, dict, dict]:
    """获取环境和服务配置，返回 (srv_config, k8s_config, service_config)"""
    envs = cfg.get("environments", {})
    env_cfg = envs.get(env)
    if not env_cfg:
        available = ", ".join(envs.keys()) or "(无)"
        raise ValueError(
            f"Environment '{env}' not found. Available: {available}"
        )
    srv_config = dict(env_cfg["server"])
    k8s_config = dict(env_cfg.get("k8s", {}))
    services = env_cfg.get("services", {})
    svc = services.get(service)
    if not svc:
        available = ", ".join(services.keys()) or "(无)"
        raise ValueError(
            f"Service '{service}' not found in environment '{env}'. Available: {available}"
        )
    return srv_config, k8s_config, svc


def map_remote_path(local_path: str, svc: dict) -> str:
    abs_local = os.path.abspath(local_path)
    app_root = svc["app_root"].rstrip("/")
    local_prefix = svc.get("local_prefix", "")

    if local_prefix:
        idx = abs_local.find(local_prefix)
        if idx >= 0:
            relative = abs_local[idx + len(local_prefix):]
        else:
            relative = os.path.basename(abs_local)
    else:
        relative = os.path.basename(abs_local)

    return app_root + "/" + relative.lstrip("/")


def validate_extension(filepath: str, allowed: list[str]) -> None:
    """校验文件后缀是否允许"""
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in allowed:
        raise ValueError(
            f"不支持的文件类型: {filepath} (后缀 {ext})\n"
            f"当前允许的后缀: {', '.join(allowed)}"
        )


def ssh_connect(srv: dict):
    """建立 paramiko SSH 连接"""
    host = srv["host"]
    port = srv.get("port", 22)
    user = srv["user"]
    password = srv.get("password")
    key_file = srv.get("key_file")

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    if key_file:
        key_path = os.path.expanduser(key_file)
        pkey = paramiko.RSAKey.from_private_key_file(key_path)
        client.connect(host, port=port, username=user, pkey=pkey, timeout=30)
    elif password:
        client.connect(host, port=port, username=user, password=password, timeout=30)
    else:
        raise ValueError(f"主机 {host} 未配置 password 或 key_file")
    return client


def ssh_exec(client, command: str, timeout: int = 30) -> tuple[int, str, str]:
    """在远程执行命令，返回 (exit_code, stdout, stderr)"""
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    exit_code = stdout.channel.recv_exit_status()
    out = stdout.read().decode("utf-8", errors="replace").strip()
    err = stderr.read().decode("utf-8", errors="replace").strip()
    return exit_code, out, err


def scp_upload(client, local_path: str, remote_path: str):
    """通过 SFTP 上传文件到远程服务器，自动创建目录"""
    sftp = client.open_sftp()
    remote_dir = os.path.dirname(remote_path)
    # 递归创建远程目录
    parts = remote_dir.strip("/").split("/")
    current = ""
    for part in parts:
        current += "/" + part
        try:
            sftp.stat(current)
        except FileNotFoundError:
            sftp.mkdir(current)
    sftp.put(local_path, remote_path)
    sftp.close()


def resolve_pods(client, namespace: str, pod_prefix) -> list[str]:
    """按 pod 前缀匹配 Pod 列表。pod_prefix 可以是字符串或字符串列表。"""
    if isinstance(pod_prefix, str):
        prefixes = [pod_prefix]
    else:
        prefixes = list(pod_prefix)
    pattern = "|".join(prefixes)
    ec, out, err = ssh_exec(
        client,
        f"kubectl get pod -n {namespace} -o name | grep -E '{pattern}'",
        timeout=15,
    )
    if ec != 0 or not out:
        raise RuntimeError(
            f"未找到匹配 {prefixes} 的 Pod (命名空间 {namespace})\n"
            + (f"stderr: {err}" if err else "")
        )
    pods = sorted(set(
        p.strip().replace("pod/", "")
        for p in out.splitlines()
        if p.strip()
    ))
    if not pods:
        raise RuntimeError(
            f"未找到匹配 {prefixes} 的 Pod (命名空间 {namespace})"
        )
    return pods


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

def _cwd() -> str:
    return os.environ.get("K8S_HOTFIX_CWD") or os.getcwd()


async def main():
    server = Server("k8s-hotfix")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name="hotfix_file",
                description=(
                    "将单个本地文件热修到远程 K8s Pod。\n"
                    "流程：校验后缀 → 映射远程路径 → scp → kubectl cp → supervisorctl 重启 → MD5 验证。\n"
                    "密码通过 paramiko 内存传递，安全无痕。需要 config.yaml 配置文件（与 server.py 同目录）。"
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "local_path": {
                            "type": "string",
                            "description": "待热修的本地文件绝对路径。如 /path/to/your/project/src/backend/viewsets/example.py",
                        },
                        "env": {
                            "type": "string",
                            "description": "环境名称（如 production、staging），与 config.yaml environments 下定义一致",
                        },
                        "service": {
                            "type": "string",
                            "description": "配置中的服务名，默认 webapp",
                            "default": "webapp",
                        },
                        "skip_restart": {
                            "type": "boolean",
                            "description": "跳过 supervisorctl 重启（仅上传文件）",
                            "default": False,
                        },
                    },
                    "required": ["local_path", "env"],
                },
            ),
            Tool(
                name="hotfix_status",
                description=(
                    "查询远程 Pod 中 supervisorctl 服务状态。\n"
                    "用于热修后确认服务是否正常运行。"
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "env": {
                            "type": "string",
                            "description": "环境名称（如 production、staging），与 config.yaml environments 下定义一致",
                        },
                        "service": {
                            "type": "string",
                            "description": "配置中的服务名，默认 webapp",
                            "default": "webapp",
                        },
                    },
                    "required": ["env"],
                },
            ),
            Tool(
                name="hotfix_preview",
                description=(
                    "预览热修操作：仅展示文件映射关系、目标 Pod 等信息，不实际执行任何操作。"
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "local_path": {
                            "type": "string",
                            "description": "待预览的本地文件绝对路径",
                        },
                        "env": {
                            "type": "string",
                            "description": "环境名称（如 production、staging），与 config.yaml environments 下定义一致",
                        },
                        "service": {
                            "type": "string",
                            "description": "配置中的服务名，默认 webapp",
                            "default": "webapp",
                        },
                    },
                    "required": ["local_path", "env"],
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        cwd = _cwd()
        env = arguments.get("env", "")
        service = arguments.get("service", "webapp")

        try:
            if name in ("hotfix_file", "hotfix_preview"):
                local_path = arguments["local_path"]
                if not os.path.isfile(local_path):
                    return [TextContent(type="text", text=f"ERROR: 本地文件不存在 {local_path}")]
                config_path = find_config(local_path, cwd)
                cfg = load_config(config_path)
                srv_config, k8s_config, svc = get_env_service(cfg, env, service)

                if name == "hotfix_preview":
                    remote_path = map_remote_path(local_path, svc)
                    allowed = svc.get("allowed_extensions", [".py"])
                    ext_ok = os.path.splitext(local_path)[1].lower() in allowed
                    if "restart_command" in svc:
                        restart_label = "docker restart"
                    elif "supervisor" in svc:
                        sc = svc["supervisor"]
                        restart_label = f"supervisor: {sc['config']} -> {sc['program']}"
                    else:
                        restart_label = "未配置"
                    lines = [
                        f"配置文件: {config_path}",
                        f"环境: {env}",
                        f"跳板机: {srv_config['host']} (user={srv_config['user']})",
                        f"命名空间: {k8s_config['namespace']}",
                        f"服务: {service}",
                        f"Pod 前缀: {svc.get('pod_prefix', 'N/A')}{' (多前缀)' if isinstance(svc.get('pod_prefix'), list) else ''}",
                        f"本机文件: {os.path.abspath(local_path)}",
                        f"Pod 路径: {remote_path}",
                        f"后缀校验: {'✅ 通过' if ext_ok else f'❌ 不通过 (允许: {allowed})'}",
                        f"重启方式: {restart_label}",
                    ]
                    return [TextContent(type="text", text="\n".join(lines))]

                if name == "hotfix_file":
                    skip_restart = arguments.get("skip_restart", False)
                    allowed = svc.get("allowed_extensions", [".py"])
                    validate_extension(local_path, allowed)

                    local_md5 = md5sum(local_path)
                    remote_path = map_remote_path(local_path, svc)
                    ns = k8s_config["namespace"]
                    ct_flag = f" -c {svc['container']}" if "container" in svc else ""

                    report = []
                    report.append(f"环境: {env}")
                    report.append(f"文件: {os.path.abspath(local_path)}")
                    report.append(f"     → {remote_path}")
                    report.append(f"MD5: {local_md5}")
                    report.append("")

                    client = ssh_connect(srv_config)
                    try:
                        temp_dir = srv_config.get("temp_dir", "/tmp/hotfix")
                        temp_file = os.path.join(temp_dir, os.path.basename(remote_path))
                        ssh_exec(client, f"mkdir -p {temp_dir}")

                        scp_upload(client, local_path, temp_file)
                        report.append(f"[上传] scp → 跳板机: ✅")

                        pods = resolve_pods(client, ns, svc["pod_prefix"])
                        report.append(f"[目标] 共 {len(pods)} 个 Pod 副本: {', '.join(pods)}\n")

                        for idx, pod in enumerate(pods, 1):
                            report.append(f"--- Pod {idx}/{len(pods)}: {pod} ---")

                            kubecp_cmd = f"kubectl cp {temp_file} {ns}/{pod}:{remote_path}{ct_flag}"
                            ec, out, err = ssh_exec(client, kubecp_cmd, timeout=30)
                            if ec != 0:
                                report.append(f"  kubectl cp: ❌ {err}")
                                continue
                            report.append(f"  kubectl cp: ✅")

                            verify_cmd = f"kubectl exec -n {ns} {pod}{ct_flag} -- md5sum {remote_path}"
                            ec, out, err = ssh_exec(client, verify_cmd, timeout=15)
                            if ec == 0 and out:
                                pod_md5 = out.split()[0]
                                match = "✅ 一致" if pod_md5 == local_md5 else "❌ 不一致"
                                report.append(f"  MD5 验证 ({pod_md5}): {match}")
                            else:
                                report.append(f"  MD5 验证: ⚠️ 无法获取")

                            if not skip_restart:
                                restart_cmd = svc.get("restart_command")
                                if restart_cmd:
                                    cmd = restart_cmd.format(
                                        namespace=ns, pod=pod,
                                        container=svc.get("container", "")
                                    )
                                    restart_label = restart_cmd.split()[0] + " ..."
                                elif "supervisor" in svc:
                                    sup_cfg = svc["supervisor"]["config"]
                                    sup_prog = svc["supervisor"]["program"]
                                    cmd = (
                                        f"kubectl exec -n {ns} {pod}{ct_flag} -- "
                                        f"supervisorctl -c {sup_cfg} restart {sup_prog}"
                                    )
                                    restart_label = f"supervisorctl restart {sup_prog}"
                                else:
                                    report.append(f"  restart: ⚠️ 未配置重启方式")
                                    continue
                                ec, out, err = ssh_exec(client, cmd, timeout=60)
                                if ec == 0:
                                    report.append(f"  {restart_label}: ✅")
                                else:
                                    report.append(
                                        f"  {restart_label}: ❌ (exit={ec})"
                                        + (f"\n  {err}" if err else ""))
                            else:
                                report.append(f"  restart: ⏭️ 已跳过")

                            report.append("")

                        ssh_exec(client, f"rm -f {temp_file}")
                        client.close()
                        return [TextContent(type="text", text="\n".join(report))]
                    except Exception:
                        client.close()
                        raise

            if name == "hotfix_status":
                config_path = find_config(cwd=cwd)
                cfg = load_config(config_path)
                srv_config, k8s_config, svc = get_env_service(cfg, env, service)

                client = ssh_connect(srv_config)
                try:
                    pods = resolve_pods(client, k8s_config["namespace"], svc["pod_prefix"])
                    ns = k8s_config["namespace"]
                    lines = [f"环境: {env} | 共 {len(pods)} 个 Pod:\n"]
                    for pod in pods:
                        ec, out, err = ssh_exec(
                            client,
                            f"kubectl get pod -n {ns} {pod} -o custom-columns=NAME:.metadata.name,STATUS:.status.phase,AGE:.status.startTime --no-headers",
                            timeout=15,
                        )
                        status = out if out else err if err else f"(exit={ec})"
                        lines.append(f"  {status}")
                    client.close()
                    return [TextContent(type="text", text="\n".join(lines))]
                except Exception:
                    client.close()
                    raise

            return [TextContent(type="text", text=f"ERROR: 未知工具 {name}")]

        except FileNotFoundError as e:
            return [TextContent(type="text", text=f"ERROR: {e}")]
        except ValueError as e:
            return [TextContent(type="text", text=f"ERROR: {e}")]
        except paramiko.AuthenticationException:
            return [TextContent(type="text", text=f"ERROR: SSH 认证失败，请检查配置中的认证信息")]
        except paramiko.SSHException as e:
            return [TextContent(type="text", text=f"ERROR: SSH 连接异常 - {e}")]
        except RuntimeError as e:
            return [TextContent(type="text", text=f"ERROR: {e}")]
        except Exception as e:
            return [TextContent(type="text", text=f"ERROR: 未知错误 - {type(e).__name__}: {e}")]

    async with stdio_server() as (read, write):
        await server.run(
            read, write,
            InitializationOptions(
                server_name="k8s-hotfix",
                server_version="1.1.0",
                capabilities={
                    "tools": {
                        "list": True,
                        "call": True,
                    }
                },
            ),
            raise_exceptions=True,
        )


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
